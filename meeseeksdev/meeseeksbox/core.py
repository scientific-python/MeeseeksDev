import base64
import hmac
import inspect
import json
import re
import threading
import time
import traceback
from asyncio import Future
from concurrent.futures import ThreadPoolExecutor as Pool

import tornado.httpserver
import tornado.ioloop
import tornado.web
import yaml
from tornado.ioloop import IOLoop
from yieldbreaker import YieldBreaker

from . import forks, janitor, usage
from .scopes import Permission
from .utils import (
    ACCEPT_HEADER_SYMMETRA,
    Authenticator,
    add_event,
    clear_caches,
    http_client,
)

green = "\033[0;32m"
yellow = "\033[0;33m"
red = "\033[0;31m"
normal = "\033[0m"

pool = Pool(6)

# Commands run on this single worker thread, not in the webhook request: GitHub
# gives up on a delivery after 10 seconds and Heroku after 30, while a backport
# can take longer, and every other webhook used to wait behind it.
#
# One worker, not more: commands clone repositories into the working
# directory, reuse those clones between runs and `os.chdir` into them (which
# changes the directory of every thread), so two of them must never run at the
# same time. They used to be serialised by running on the event loop; this
# keeps them serialised, in arrival order.
command_executor = Pool(max_workers=1, thread_name_prefix="command")


def _run_logged(description, fn, *args):
    """Run `fn(*args)` on the command worker, logging its duration and errors.

    An exception in a command used to reach Tornado, which logged it; on the
    worker it would be silently stored on a Future nobody reads.
    """
    started = time.monotonic()
    print(f"    :: starting {description}")
    try:
        fn(*args)
    except Exception:
        print(red + f"    :: {description} failed" + normal)
        traceback.print_exc()
    finally:
        print(f"    :: finished {description} in {time.monotonic() - started:.1f}s")


# Work queued on `command_executor` that has not finished yet, and when the
# last of it did: the fork janitor only runs once the bot has been idle.
_activity_lock = threading.Lock()
_pending_commands = 0
_last_command_done = time.monotonic()


def _command_done(description, fn, *args):
    global _pending_commands, _last_command_done
    try:
        _run_logged(description, fn, *args)
    finally:
        with _activity_lock:
            _pending_commands -= 1
            _last_command_done = time.monotonic()


def submit_command(description, fn, *args):
    """Queue `fn(*args)` on the command worker, counting it as activity."""
    global _pending_commands
    with _activity_lock:
        _pending_commands += 1
    print(f"    :: queued {description}")
    return command_executor.submit(_command_done, description, fn, *args)


def idle_for(seconds: float) -> bool:
    """Whether no command is queued or running, and none finished in the last `seconds`."""
    with _activity_lock:
        return _pending_commands == 0 and time.monotonic() - _last_command_done >= seconds


class Config:
    key = None
    botname = None
    at_botname = None
    integration_id: int | None = None
    webhook_secret = None
    personal_account_name = None
    personal_account_token = None
    # Users trusted on every repository the bot is installed on, regardless of
    # their GitHub permissions there. Empty by default, never None, so that
    # validate() does not treat "no superusers" as missing configuration.
    superusers: list = []
    # Issue to post usage counts to, e.g. "MeeseeksBox/logs#1"; empty: off.
    usage_report_issue = ""
    # Seconds between fork clean-up steps while idle (see janitor.py); 0: off.
    fork_janitor_interval = 0
    # Account logins (or installation ids) to uninstall the app from at startup.
    uninstall_accounts: list = []
    # Also delete the personal account's forks of those accounts' repositories.
    uninstall_delete_forks = False

    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)

    def validate(self):
        missing = [
            attr
            for attr in dir(self)
            if not attr.startswith("_") and getattr(self, attr) is None and attr != "key"
        ]
        if missing:
            raise ValueError(f"The following configuration options are missing : {missing}")
        return self


def verify_signature(payload, signature, secret):
    """
    Make sure hooks are encoded correctly
    """
    expected = "sha1=" + hmac.new(secret.encode("ascii"), payload, "sha1").hexdigest()
    return hmac.compare_digest(signature, expected)


class BaseHandler(tornado.web.RequestHandler):
    def error(self, message):
        self.set_status(500)
        self.write({"status": "error", "message": message})

    def success(self, message="", payload=None):
        self.write({"status": "success", "message": message, "data": payload or {}})


class MainHandler(BaseHandler):
    def get(self):
        self.finish("No")


def _strip_extras(c):
    if c.startswith("please "):
        c = c[6:].lstrip()
    if c.startswith("run "):
        c = c[4:].lstrip()
    return c


def process_mentioning_comment(body: str, bot_re: re.Pattern) -> list:
    """
    Given a comment body and a bot name parse this into a tuple of (command, arguments)
    """
    lines = body.splitlines()
    lines = [
        l.strip()
        for l in lines
        if (bot_re.search(l) and not l.startswith(">"))
        or l.startswith("!msbox")
        or l.startswith("bot>")
    ]
    nl = []
    for l in lines:
        if l.startswith("!msbox"):
            nl.append(l.split("!msbox")[-1].strip())
        elif l.startswith("bot>"):
            nl.append(l.split("bot>")[-1].strip())
        else:
            nl.append(bot_re.split(l)[-1].strip())

    command_args = [_strip_extras(l).split(" ", 1) for l in nl]
    command_args = [c if len(c) > 1 else [c[0], None] for c in command_args]
    return command_args


class WebHookHandler(MainHandler):
    def initialize(self, actions, config, auth, *args, **kwargs):
        self.actions = actions
        self.config = config
        self.auth = auth
        super().initialize(*args, **kwargs)

    def get(self):
        self.finish("Webhook alive and listening")

    def post(self):
        if self.config.forward_staging_url:
            try:

                def fn(req, url):
                    try:
                        headers = {
                            k: req.headers[k]
                            for k in (
                                "content-type",
                                "User-Agent",
                                "X-GitHub-Delivery",
                                "X-GitHub-Event",
                                "X-Hub-Signature",
                            )
                        }
                        with http_client() as client:
                            return client.request("POST", url, headers=headers, content=req.body)
                    except Exception:
                        import traceback

                        traceback.print_exc()

                pool.submit(fn, self.request, self.config.forward_staging_url)
            except Exception:
                print(red + "failure to forward")
                import traceback

                traceback.print_exc()
        if "X-Hub-Signature" not in self.request.headers:
            add_event("attack", {"type": "no X-Hub-Signature"})
            return self.error("WebHook not configured with secret")

        if not verify_signature(
            self.request.body,
            self.request.headers["X-Hub-Signature"],
            self.config.webhook_secret,
        ):
            add_event("attack", {"type": "wrong signature"})
            return self.error("Cannot validate GitHub payload with provided WebHook secret")

        payload = tornado.escape.json_decode(self.request.body)
        org = payload.get("repository", {}).get("owner", {}).get("login")
        if not org:
            org = payload.get("issue", {}).get("repository", {}).get("owner", {}).get("login")
            print("org in issue", org)

        if payload.get("action", None) in [
            "edited",
            "assigned",
            "labeled",
            "opened",
            "created",
            "submitted",
        ]:
            add_event("ignore_org_missing", {"edited": "reason"})
        else:
            if hasattr(self.config, "org_allowlist") and (org not in self.config.org_allowlist):
                add_event("post", {"reject_organisation": org})

        sender = payload.get("sender", {}).get("login", {})
        if hasattr(self.config, "user_denylist") and (sender in self.config.user_denylist):
            add_event("post", {"blocked_user": sender})
            self.finish("Blocked user.")
            return

        action = payload.get("action", None)
        add_event("post", {"accepted_action": action})
        unknown_repo = red + "<unknown repo>" + normal
        repo = payload.get("repository", {}).get("full_name", unknown_repo)
        if repo == unknown_repo:
            import there

            there.print(json.dumps(payload))
        if payload.get("commits"):
            # TODO
            etype = self.request.headers.get("X-GitHub-Event")
            num = payload.get("size")
            ref = payload.get("ref")
            by = payload.get("pusher", {}).get("name")
            print(
                green
                + f"(https://github.com/{repo}) `{num}` commit(s) were pushed to `{ref}` by `{by}` – type: {etype}"
            )
            self.finish("commits were pushed to {repo}")
            return

        if action:
            return self.dispatch_action(action, payload)
        else:
            event_type = self.request.headers.get("X-GitHub-Event")
            if event_type == "pull_request":
                return self.finish()

            if event_type in {
                "status",
                "fork",
                "deployment_status",
                "deployment",
                "delete",
                "push",
                "create",
            }:
                print(f"(https://github.com/{repo}) Not handling event type `{event_type}` yet.")
                return self.finish()

            print(f"({repo}) No action available for the webhook :", event_type)

    @property
    def mention_bot_re(self):
        botname = self.config.botname
        return re.compile("@?" + re.escape(botname) + r"(?:\[bot\])?", re.IGNORECASE)

    def dispatch_action(self, type_: str, payload: dict) -> Future:
        botname = self.config.botname
        repo = payload.get("repository", {}).get("full_name", red + "<unknown repo>" + normal)
        # new issue/PR opened
        if type_ == "opened":
            issue = payload.get("issue", None)
            if not issue:
                pr_number = payload.get("pull_request", {}).get("number", None)
                print(green + f"(https://github.com/{repo}/pull/{pr_number}) `opened`.")
                return self.finish("Not really good, request has no issue")
            if issue:
                user = payload["issue"]["user"]["login"]
                if user == self.config.botname.lower() + "[bot]":
                    return self.finish("Not responding to self")
            # todo dispatch on on-open

        elif type_ == "added":
            installation = payload.get("installation", None)
            if installation and installation.get("account"):
                print(f"({repo}) we got a new installation.")
                self.auth._build_auth_id_mapping()
                return self.finish()
            else:
                pass
                # print("can't deal with this kind of payload yet", payload)
        # new comment created
        elif type_ == "created":
            comment = payload.get("comment", None)
            installation = payload.get("installation", None)
            issue = payload.get("issue", {})
            no_issue_number = red + "<no issue number>" + normal
            # commit_comment / discussion_comment events have neither: keep the
            # log lines below from failing with an UnboundLocalError (500).
            what = "issues"
            if not issue:
                pull_request = payload.get("pull_request", {})
                if pull_request:
                    what = "pulls"
                    number = pull_request.get("number", no_issue_number)
                else:
                    number = no_issue_number
            else:
                what = "issues"
                number = issue.get("number", no_issue_number)

            if number is no_issue_number:

                print(list(payload.keys()))
            if comment:
                user = payload["comment"]["user"]["login"]
                if user == botname.lower() + "[bot]":
                    print(
                        green
                        + f"(https://github.com/{repo}/{what}/{number}) Not responding to self"
                    )
                    return self.finish("Not responding to self")
                if "[bot]" in user:
                    print(
                        green
                        + f"(https://github.com/{repo}/{what}/{number}) Not responding to another bot ({user})"
                    )
                    return self.finish("Not responding to another bot")
                body = payload["comment"]["body"]
                if self.mention_bot_re.findall(body) or ("!msbox" in body):
                    self.dispatch_in_background(body, payload, user)
                else:
                    pass
                    # import textwrap
                    # print(f'({repo}/{what}/{number}) Was not mentioned by ',
                    #       #self.config.botname,')\n',
                    #       #textwrap.indent(body,
                    #       user, 'on', f'{what}/{number}')
            elif installation and installation.get("account"):
                print(f"({repo}) we got a new installation.")
                self.auth._build_auth_id_mapping()
                return self.finish()
            else:
                print("not handled", payload)
        elif type_ == "submitted":
            # print(f'({repo}) ignoring `submitted`')
            pass
        else:
            if type_ == "closed":
                is_pr = payload.get("pull_request", {})
                num = is_pr.get("number", "????")
                merged = is_pr.get("merged", None)
                action = is_pr.get("action", None)
                if is_pr:
                    self.delete_backport_branch(payload)
                    merged_by = is_pr.get("merged_by", {})
                    if merged_by is None:
                        merged_by = {}
                    login = merged_by.get("login")
                    print(
                        green
                        + f"(https://github.com/{repo}/pull/{num}) merged (action: {action}, merged:{merged}) by {login}"
                    )
                    if merged_by:
                        description = []
                        try:
                            raw_labels = is_pr.get("labels", [])
                            if raw_labels:
                                installation_id = payload["installation"]["id"]
                                session = self.auth.session(installation_id)
                                for raw_label in raw_labels:
                                    label = session.ghrequest(
                                        "GET",
                                        raw_label.get("url", ""),
                                        override_accept_header=ACCEPT_HEADER_SYMMETRA,
                                    ).json()
                                    # apparently can still be none-like ?
                                    label_desc = label.get("description", "") or ""
                                    description.append(label_desc.replace("&", "\n"))
                        except Exception:
                            import traceback

                            traceback.print_exc()
                        milestone = is_pr.get("milestone", {})
                        if milestone:
                            description.append(milestone.get("description", "") or "")
                        description_str = "\n".join(description)
                        if "on-merge:" in description_str and is_pr["base"]["ref"] in (
                            "master",
                            "main",
                        ):
                            did_backport = False
                            for description_line in description_str.splitlines():
                                line = description_line.strip()
                                if line.startswith("on-merge:"):
                                    todo = line[len("on-merge:") :].strip()
                                    self.dispatch_in_background(
                                        "@meeseeksdev " + todo,
                                        payload,
                                        merged_by["login"],
                                        source=usage.ON_MERGE,
                                    )
                                    did_backport = True
                            if not did_backport:
                                print(
                                    '"on-merge:" found in milestone description, but unable to parse command.',
                                    'Is "on-merge:" on a separate line?',
                                )
                                print(description_str)
                        else:
                            print(
                                f'PR is not targeting main/master branch ({is_pr["base"]["ref"]}),'
                                'or "on-merge:" not in milestone (or label) description:'
                            )
                            print(description_str)
                    else:
                        print(f"({repo}) Hum, closed, PR but not merged")
                else:
                    pass
                    # print("can't deal with `", type_, "` (for issues) yet")
            elif type_ == "milestoned":
                pass
            else:
                pass
                # print(f"({repo}) can't deal with `{type_}` yet")
        return self.finish()

    # def _action_allowed(args):
    #     """
    #     determine if an action requester can make an action

    #     Typically only
    #       - the requester have a permission higher than the required permission.

    #     Or:
    #       - If pull-request, the requester is the author.
    #     """

    def delete_backport_branch(self, payload: dict) -> None:
        """Delete the fork branch of a backport Pull Request that was just closed.

        Merged or not, the branch is of no further use: asking for the backport
        again pushes a fresh one, and used to fail while the old one was there.
        """
        pull_request = payload.get("pull_request") or {}
        found = forks.bot_backport_branch(pull_request, self.config.personal_account_name)
        installation_id = (payload.get("installation") or {}).get("id")
        if not found or installation_id is None:
            return
        fork, branch = found
        session = self.auth.session(installation_id)
        submit_command(f"deleting {fork}:{branch}", forks.delete_branch, session, fork, branch)

    def dispatch_in_background(
        self, body: str, payload: dict, user: str, source: str = usage.COMMENT
    ) -> None:
        """Queue `dispatch_on_mention` on the command worker and return at once."""
        repo = payload.get("repository", {}).get("full_name", "<unknown repo>")
        submit_command(
            f"commands from {user} on {repo}", self.dispatch_on_mention, body, payload, user, source
        )

    def dispatch_on_mention(
        self, body: str, payload: dict, user: str, source: str = usage.COMMENT
    ) -> None:
        """
        Core of the logic that let people require actions from the bot.

        Logic is relatively strait forward at the base,
        let `user` only trigger action it has sufficient permissions to do so.

        Typically an action can be done if you are at least:
            - owner
            - admin
            - have write permission
            - read permissions
            - no permission.

        It is a bit trickier in the following case.

            - You are a PR author (and owner of the branch you require to be merged)

              The bot should still let you do these actions

            - You request permission to multiple repo, agreed only if you have
              at least write permission to the other repo.

            - You are a maintainer and request access to a repo from which a PR
              is coming.

        """

        # to dispatch to commands
        installation_id = payload["installation"]["id"]
        org = payload["repository"]["owner"]["login"]
        repo = payload["repository"]["name"]
        pull_request = payload.get("issue", payload).get("pull_request")
        pr_author = None
        pr_origin_org_repo = None
        origin_repo_org = None
        allow_edit_from_maintainer = None
        session = self.auth.session(installation_id)
        if pull_request:
            # The PR author _may_ not have access to origin branch
            pr_author = payload.get("issue", {"user": {"login": None}})["user"]["login"]
            pr = session.ghrequest("GET", pull_request["url"]).json()
            # `head.repo` and `head.user` are null when the fork the PR was
            # opened from has since been deleted. Nothing can be pushed to a
            # branch that no longer exists, so leave the origin unset and let
            # the permission checks below fall back to the target repository.
            head = pr["head"]
            if head["repo"]:
                pr_origin_org_repo = head["repo"]["full_name"]
            if head["user"]:
                origin_repo_org = head["user"]["login"]
            allow_edit_from_maintainer = pr["maintainer_can_modify"]

        # might want to just look at whether the commenter has permission over said branch.
        # you _may_ have multiple contributors to a PR.
        is_legitimate_author = (pr_author == user) and (pr_author == origin_repo_org)
        if is_legitimate_author:
            print(user, "is legitimate author of this PR, letting commands go through")

        permission_level = session._get_permission(org, repo, user)
        command_args = process_mentioning_comment(body, self.mention_bot_re)
        for command, arguments in command_args:
            print("    :: treating", command, arguments)
            add_event(
                "dispatch",
                {
                    "mention": {
                        "user": user,
                        "organisation": org,
                        "repository": f"{org}/{repo}",
                        "command": command,
                    }
                },
            )
            handler = self.actions.get(command.lower(), None)
            command = command.lower()

            # Which part of .meeseeksdev.yml allowed the command, if any.
            yaml_grant: dict = {}

            def user_can(user, command, repo, org, session):
                """
                callback to test whether the current user has custom permission set on said repository.
                """
                try:
                    path = ".meeseeksdev.yml"
                    resp = session.ghrequest(
                        "GET",
                        f"https://api.github.com/repos/{org}/{repo}/contents/{path}",
                        raise_for_status=False,
                    )
                except Exception:
                    print(red + "An error occurred getting repository config file." + normal)
                    import traceback

                    traceback.print_exc()
                    return False, {}
                conf = {}
                if resp.status_code == 404:
                    print(yellow + "config file not found" + normal)
                elif resp.status_code != 200:
                    print(red + f"unknown status code {resp.status_code}" + normal)
                    resp.raise_for_status()
                else:
                    conf = yaml.safe_load(base64.decodebytes(resp.json()["content"].encode()))
                    print(green + f"should test if {user} can {command} on {repo}/{org}" + normal)
                    # print(green + json.dumps(conf, indent=2) + normal)

                if user in conf.get("usr_denylist", []):
                    return False, {}

                user_section = conf.get("users", {}).get(user, {})

                custom_allowed_commands = user_section.get("can", [])

                print(f"Custom allowed command for {user} are", custom_allowed_commands)

                if command in custom_allowed_commands:
                    print(yellow + f"would allow {user} to {command}")
                    yaml_grant["by"] = usage.YAML_USER
                    if "config" in user_section:
                        user_section_config = user_section.get("config", {})
                        if isinstance(user_section_config, list):
                            print("pop0 from user_config")
                            user_section_config = user_section_config[0]
                        local_config = user_section_config.get(command, None)
                        if local_config:
                            print("returning local_config", local_config)
                            return True, local_config
                    return True, {}

                everyone_section = conf.get("special", {}).get("everyone", {})
                everyone_allowed_commands = everyone_section.get("can", [])

                print("with everyone taken into account", everyone_allowed_commands)
                if command in everyone_allowed_commands:
                    print(yellow + f"would allow {user} (via everyone) to do {command}")
                    yaml_grant["by"] = usage.YAML_EVERYONE
                    if "config" in everyone_section:
                        everyone_section_config = everyone_section.get("config", {})
                        if isinstance(everyone_section_config, list):
                            print("pop0 from user_config")
                            everyone_section_config = everyone_section_config[0]
                        local_config = everyone_section_config.get(command, None)
                        if local_config:
                            print("returning local_config", local_config)
                            return True, local_config
                    return True, {}

                print(yellow + f"would not allow {user} to {command}")
                return False, {}

            if handler:
                print("    :: testing who can use ", str(handler))
                per_repo_config_allows = None
                local_config = {}
                try:
                    per_repo_config_allows, local_config = user_can(
                        user, command, repo, org, session
                    )
                except Exception:
                    print(red + "error runnign user_can" + normal)
                    import traceback

                    traceback.print_exc()

                has_scope = permission_level.value >= handler.scope.value
                if has_scope:
                    local_config = {}

                if has_scope:
                    if user.lower() in self.auth.superusers:
                        allowed_by = usage.SUPERUSER
                    else:
                        allowed_by = usage.PERMISSION
                elif is_legitimate_author and getattr(handler, "let_author", False):
                    allowed_by = usage.PR_AUTHOR
                elif per_repo_config_allows:
                    allowed_by = yaml_grant.get("by", "yaml")
                else:
                    allowed_by = usage.DENIED
                usage.recorder.record(
                    command=command,
                    repo=f"{org}/{repo}",
                    source=source,
                    allowed_by=allowed_by,
                )

                if (has_scope) or (
                    is_legitimate_author
                    and getattr(handler, "let_author", False)
                    or per_repo_config_allows
                ):
                    print(
                        "    :: authorisation granted ",
                        handler.scope,
                        "custom_rule:",
                        per_repo_config_allows,
                        local_config,
                    )
                    is_gen = inspect.isgeneratorfunction(handler)
                    maybe_gen = handler(
                        session=session,
                        payload=payload,
                        arguments=arguments,
                        local_config=local_config,
                    )
                    if is_gen:
                        gen = YieldBreaker(maybe_gen)
                        for org_repo in gen:
                            torg, trepo = org_repo.split("/")
                            target_session = self.auth.get_session(org_repo)

                            if target_session:
                                # TODO, if PR, admin and request is on source repo, allows anyway.
                                # we may need to also check allow edit from maintainer and provide
                                # another decorator for safety.
                                # @access_original_branch.

                                if target_session.has_permission(
                                    torg, trepo, user, Permission.write
                                ) or (
                                    pr_origin_org_repo == org_repo and allow_edit_from_maintainer
                                ):
                                    gen.send(target_session)
                                else:
                                    gen.send(None)
                            else:
                                print("org/repo not found", org_repo, self.auth.idmap)
                                gen.send(None)
                else:
                    try:
                        issue_or_pr = payload.get("issue", payload.get("pull_request"))
                        assert issue_or_pr is not None
                        comment_url = issue_or_pr["comments_url"]
                        user = payload["comment"]["user"]["login"]
                        session.post_comment(
                            comment_url,
                            f"Awww, sorry {user} you do not seem to be allowed to do that, please ask a repository maintainer.",
                        )
                    except Exception:
                        import traceback

                        traceback.print_exc()
                    print(
                        "I Cannot let you do that: requires",
                        handler.scope.value,
                        " you have",
                        permission_level.value,
                    )
            else:
                print("unnknown command", command)
                usage.recorder.record(
                    command="<unknown>",
                    repo=f"{org}/{repo}",
                    source=source,
                    allowed_by=usage.UNKNOWN_COMMAND,
                )


class MeeseeksBox:
    def __init__(self, commands, config):
        add_event("status", {"state": "starting"})
        self.commands = commands
        self.application = None
        self.config = config
        self.port = config.port
        self.auth = Authenticator(
            self.config.integration_id,
            self.config.key,
            self.config.personal_account_token,
            self.config.personal_account_name,
            self.config.superusers,
            self.config.uninstall_accounts,
        )

    def sig_handler(self, sig, frame):
        print(yellow, "Caught signal: %s, Shutting down..." % sig, normal)
        add_event("status", {"state": "stopping"})
        IOLoop.instance().add_callback_from_signal(self.shutdown)

    def report_usage(self, reason):
        if self.config.usage_report_issue:
            usage.report(usage.recorder, self.auth, self.config.usage_report_issue, reason)

    def shutdown(self):
        print("in shutdown")
        self.server.stop()

        # Drop commands that have not started; a running one is left to finish
        # if it can before the dyno is killed. GitHub does not redeliver
        # webhooks on its own, so dropped commands have to be asked again.
        dropped = command_executor._work_queue.qsize()
        if dropped:
            print(red, f"dropping {dropped} queued command(s)", normal)
        command_executor.shutdown(wait=False, cancel_futures=True)

        # Dynos restart at least daily: report what was counted since the last
        # report before going, Heroku leaves 30 s after SIGTERM.
        self.report_usage("shutdown")

        io_loop = IOLoop.instance()

        def stop_loop():
            print(red, "stopping now...", normal)
            io_loop.stop()

        print(yellow, "stopping soon...", normal)
        io_loop.add_timeout(time.time() + 5, stop_loop)

    def start_janitor(self) -> None:
        """Clean the bot's forks one step at a time, when idle (see janitor.py)."""
        interval = self.config.fork_janitor_interval
        if not interval or not self.config.personal_account_token:
            print("fork janitor: off")
            return
        print(f"fork janitor: one step every {interval}s when idle")
        fork_janitor = janitor.ForkJanitor(
            janitor.TokenRequester(self.config.personal_account_token),
            self.config.personal_account_name,
        )
        running = threading.Event()

        def step() -> None:
            try:
                print("    [janitor]", fork_janitor.step())
            except Exception:
                print(red + "    [janitor] step failed" + normal)
                traceback.print_exc()
            finally:
                running.clear()

        def tick() -> None:
            # Steps are not counted as activity, so they don't hold each other
            # back; a command arriving during one waits for that step only.
            if running.is_set() or not idle_for(interval):
                return
            running.set()
            command_executor.submit(step)

        tornado.ioloop.PeriodicCallback(tick, 1000 * interval).start()

    def start(self):
        self.application = tornado.web.Application(
            [
                (r"/", MainHandler),
                (
                    r"/webhook",
                    WebHookHandler,
                    {
                        "actions": self.commands,
                        "config": self.config,
                        "auth": self.auth,
                    },
                ),
            ]
        )

        self.server = tornado.httpserver.HTTPServer(self.application)
        self.server.listen(self.port)

        # Clear caches once per day.
        callback_time_ms = 1000 * 60 * 60 * 24
        clear_cache_callback = tornado.ioloop.PeriodicCallback(clear_caches, callback_time_ms)
        clear_cache_callback.start()

        # Report usage counts every 6 hours, off the event loop.
        if self.config.usage_report_issue:
            print("usage: reporting to", self.config.usage_report_issue)

            def report_periodically() -> None:
                pool.submit(self.report_usage, "periodic")

            usage_callback = tornado.ioloop.PeriodicCallback(
                report_periodically, 1000 * 60 * 60 * 6
            )
            usage_callback.start()

        self.start_janitor()

        loop = IOLoop.instance()
        loop.add_callback(self.startup_mapping)
        loop.start()

    def startup_mapping(self) -> None:
        self.auth._build_auth_id_mapping()
        if self.config.uninstall_delete_forks:
            pool.submit(self.delete_uninstalled_forks)

    def delete_uninstalled_forks(self) -> None:
        """Delete the bot's forks of repositories whose owner was uninstalled."""
        owners = self.auth.uninstalled_owners
        if not owners or not self.config.personal_account_token:
            return
        print("[uninstall] deleting forks of", ", ".join(sorted(owners)))
        try:
            forks.delete_forks_of(
                janitor.TokenRequester(self.config.personal_account_token),
                self.config.personal_account_name,
                owners,
                keep=self.auth.installed_owners,
            )
        except Exception:
            print(red + "[uninstall] deleting forks failed" + normal)
            traceback.print_exc()
