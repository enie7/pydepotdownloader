from types import SimpleNamespace

from steam.enums import EResult

from pydepotdownloader.eresults import UnknownEResult, eresult, members
from pydepotdownloader.steam3_session import Steam3Session


def test_known_value_is_the_member():
    assert eresult(63) is EResult.AccountLogonDenied


def test_unknown_value_keeps_its_number_and_a_name():
    result = eresult(121)
    assert isinstance(result, UnknownEResult)
    assert result == 121 and result != EResult.OK
    assert result.name == "EResult 121"


def test_members_skips_names_the_library_lacks():
    assert members("AccessDenied", "NoSuchResultName") == (EResult.AccessDenied,)


class FakeSettings:
    def __init__(self):
        self.login_tokens = {"someone": "token"}
        self.saved = False

    def save(self):
        self.saved = True


def session_using_token():
    """A Steam3Session that logged on with a saved token, without connecting anywhere."""
    session = Steam3Session.__new__(Steam3Session)
    session.config = SimpleNamespace(remember_password=True, cell_id=1)
    session.logon_details = SimpleNamespace(username="someone", access_token="token")
    session.account_settings = FakeSettings()
    session.aborted = []
    session._abort = lambda *args: session.aborted.append(args)
    return session


def test_rejected_token_is_dropped_not_a_crash(capsys):
    session = session_using_token()
    assert session._handle_log_on_result(int(EResult.AccessDenied)) is False
    assert "someone" not in session.account_settings.login_tokens and session.account_settings.saved
    assert "Access token was rejected (AccessDenied)" in capsys.readouterr().out


def test_unknown_logon_result_is_reported(capsys):
    session = session_using_token()
    assert session._handle_log_on_result(121) is False
    assert "Unable to login to Steam3: EResult 121" in capsys.readouterr().out
