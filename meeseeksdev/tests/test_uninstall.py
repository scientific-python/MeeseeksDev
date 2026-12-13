"""Uninstalling the app from accounts listed in UNINSTALL_ACCOUNTS at startup."""

import httpx

from ..meeseeksbox.utils import Authenticator


def installation(iid, login, **extra):
    return {"id": iid, "account": {"login": login}, **extra}


class FakeAuth(Authenticator):
    """Records app-authenticated requests instead of sending them."""

    def __init__(self, uninstall_accounts, statuses=None):
        super().__init__(1, "key", None, None, uninstall_accounts=uninstall_accounts)
        self.requests = []
        self.statuses = statuses or {}

    def _integration_authenticated_request(self, method, url, json=None):
        self.requests.append((method, url))
        status = self.statuses.get(url, 204)
        if isinstance(status, Exception):
            raise status
        return httpx.Response(status, request=httpx.Request(method, url))


INSTALLATIONS = [
    installation(1, "Keep"),
    installation(2, "LukaPitamic"),
    installation(3, "metapub", suspended_at="2020-01-01T00:00:00Z"),
    installation(4, "Other"),
]


def test_nothing_listed_does_nothing():
    auth = FakeAuth([])
    assert auth._uninstall_listed(INSTALLATIONS) == INSTALLATIONS
    assert auth.requests == []


def test_deletes_matching_case_insensitive_and_skips_missing(capsys):
    auth = FakeAuth(["lukapitamic", "METAPUB", "gone-away"])
    kept = auth._uninstall_listed(INSTALLATIONS)
    assert [i["id"] for i in kept] == [1, 4]
    assert auth.requests == [
        ("DELETE", "https://api.github.com/app/installations/2"),
        ("DELETE", "https://api.github.com/app/installations/3"),
    ]
    out = capsys.readouterr().out
    assert "Installation 2 (LukaPitamic): uninstalled" in out
    assert "Installation 3 (metapub): uninstalled" in out
    assert "Uninstall gone-away: no current installation, skipped" in out


def test_matches_installation_id():
    auth = FakeAuth(["4"])
    assert [i["id"] for i in auth._uninstall_listed(INSTALLATIONS)] == [1, 2, 3]


def test_runs_once_per_process():
    auth = FakeAuth(["other"])
    auth._uninstall_listed(INSTALLATIONS)
    # A later rebuild (someone installed the app) must not delete again.
    assert auth._uninstall_listed(INSTALLATIONS) == INSTALLATIONS
    assert len(auth.requests) == 1


def test_failures_keep_the_installation(capsys):
    base = "https://api.github.com/app/installations/"
    auth = FakeAuth(
        ["keep", "lukapitamic", "other"],
        statuses={base + "1": 500, base + "2": 404, base + "4": RuntimeError("boom")},
    )
    kept = auth._uninstall_listed(INSTALLATIONS)
    # 404: already uninstalled, so not mapped either.
    assert [i["id"] for i in kept] == [1, 3, 4]
    out = capsys.readouterr().out
    assert "Installation 1 (Keep): uninstall failed: 500" in out
    assert "Installation 2 (LukaPitamic): already gone" in out
    assert "Installation 4 (Other): uninstall failed: RuntimeError('boom')" in out


def test_startup_mapping_skips_uninstalled(monkeypatch):
    auth = FakeAuth(["lukapitamic"])
    monkeypatch.setattr(auth, "list_installations", lambda: INSTALLATIONS[:2])
    walked = []

    def update(installation):
        walked.append(installation["id"])
        return ""

    monkeypatch.setattr(auth, "_update_installation", update)
    auth._build_auth_id_mapping()
    assert walked == [1]


def test_tracks_uninstalled_and_installed_owners():
    auth = FakeAuth(["lukapitamic", "Gone-Away", "999"], statuses={})
    auth._uninstall_listed(INSTALLATIONS)
    # Installation ids that matched nothing are not account names.
    assert auth.uninstalled_owners == {"lukapitamic", "gone-away"}
    assert auth.installed_owners == {"keep", "metapub", "other"}


class FakeRequester:
    """The personal account's side of the API, for `forks.delete_forks_of`."""

    def __init__(self, forks, delete_status=204):
        # fork name -> upstream full name (None: not a fork)
        self.forks = forks
        self.delete_status = delete_status
        self.deleted = []

    def personal_request(self, method, url, json=None, raise_for_status=True):
        request = httpx.Request(method, url)
        path = url.removeprefix("https://api.github.com")
        if method == "GET" and path.startswith("/users/bot/repos"):
            body = [{"name": n, "fork": up is not None} for n, up in self.forks.items()]
            return httpx.Response(200, json=body, request=request)
        name = path.removeprefix("/repos/bot/")
        if method == "GET":
            up = self.forks[name]
            return httpx.Response(200, json={"parent": {"full_name": up}}, request=request)
        if method == "DELETE":
            self.deleted.append(name)
            return httpx.Response(self.delete_status, request=request)
        raise AssertionError((method, url))


def test_delete_forks_of_only_targets_and_never_installed(capsys):
    from ..meeseeksbox.forks import delete_forks_of

    requester = FakeRequester(
        {
            "pystuff": "LukaPitamic/pystuff",
            "numpy": "numpy/numpy",
            "astro": "aragilar/astro",
            "mine": None,
        }
    )
    deleted = delete_forks_of(
        requester, "bot", ["lukapitamic", "Aragilar", "numpy"], keep=["NumPy"]
    )
    assert deleted == ["bot/pystuff", "bot/astro"]
    assert requester.deleted == ["pystuff", "astro"]
    assert (
        "[uninstall] deleted fork bot/pystuff (of LukaPitamic/pystuff)" in capsys.readouterr().out
    )


def test_delete_forks_of_reports_refusals(capsys):
    from ..meeseeksbox.forks import delete_forks_of

    requester = FakeRequester({"pystuff": "LukaPitamic/pystuff"}, delete_status=403)
    assert delete_forks_of(requester, "bot", ["lukapitamic"]) == []
    assert "could not delete fork bot/pystuff (of LukaPitamic/pystuff): 403" in (
        capsys.readouterr().out
    )


def test_delete_forks_of_nothing_to_do():
    from ..meeseeksbox.forks import delete_forks_of

    requester = FakeRequester({})
    assert delete_forks_of(requester, "bot", ["numpy"], keep=["numpy"]) == []
