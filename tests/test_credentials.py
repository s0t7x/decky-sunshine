"""Credentials and pairing.

Sunshine's Web API is Basic-auth'd, and the plugin keeps the header rather than
the password. Two things follow: the header has to round-trip back into a
username and password for the panel to show, and a malformed one must not take
the panel down with it - it comes out of a settings file that survives plugin
updates and can be anything.

Pairing is the other half. Since Sunshine 2026.914 a client that starts pairing
opens a pending request with an id; the PIN goes to that id, and Sunshine
answers only once the client has finished the handshake - so its status is
the answer (it no longer says true for any PIN, LizardByte/Sunshine#3944).
"""

import pytest

from sunshine import RequestError, RequestResult


# --- the header ---------------------------------------------------------------

def test_credentials_become_a_basic_auth_header(bare_controller):
    controller = bare_controller(authHeader="")

    header = controller.setCredentials("decky_sunshine", "hunter2")

    assert header == "Basic ZGVja3lfc3Vuc2hpbmU6aHVudGVyMg=="
    assert controller.authHeader == header


def test_an_incomplete_pair_is_refused_rather_than_encoded(bare_controller, logger):
    """A header built from half a login authenticates nothing and would replace
    one that works."""
    controller = bare_controller(authHeader="Basic ZXhpc3Rpbmc=")

    assert controller.setCredentials("user", "") == ""
    assert controller.setCredentials("", "secret") == ""
    assert controller.authHeader == "Basic ZXhpc3Rpbmc=", "the old one is untouched"
    assert "No username or password provided for setting AuthHeader" in logger.infos


def test_the_header_round_trips_back_into_a_login(bare_controller):
    controller = bare_controller(authHeader="")
    controller.setCredentials("decky_sunshine", "hunter2")

    assert controller.getCredentials() == {"username": "decky_sunshine",
                                           "password": "hunter2"}


def test_a_password_containing_a_colon_survives_the_round_trip(bare_controller):
    """Only the first colon separates the two - _initSunshine's generated
    password is url-safe base64, but a user may type anything."""
    controller = bare_controller(authHeader="")
    controller.setCredentials("user", "a:b:c")

    assert controller.getCredentials()["password"] == "a:b:c"


def test_no_header_means_no_credentials(bare_controller, logger):
    controller = bare_controller(authHeader="")

    assert controller.getCredentials() is None
    assert "AuthHeader is not set or invalid" in logger.infos


def test_a_header_of_another_scheme_is_not_decoded(bare_controller, logger):
    """The payload here would decode cleanly to user:pass, so only the scheme
    check can be what refuses it."""
    controller = bare_controller(authHeader="Bearer dXNlcjpwYXNz")

    assert controller.getCredentials() is None
    assert "AuthHeader is not set or invalid" in logger.infos


def test_a_corrupt_header_does_not_take_the_panel_down(bare_controller, logger):
    """It comes from the settings file, which survives plugin updates and can
    hold anything an older version wrote."""
    controller = bare_controller(authHeader="Basic not-base64!!")

    assert controller.getCredentials() is None
    assert logger.raised_with_traceback(
        "An error occurred when decoding credentials from AuthHeader")


def test_a_header_without_a_colon_is_not_a_login(bare_controller):
    controller = bare_controller(authHeader="Basic dXNlcm5hbWU=")   # "username"

    assert controller.getCredentials() is None


# --- are they valid -----------------------------------------------------------

@pytest.fixture
def checker(bare_controller):
    def _make(running=True, result=None):
        controller = bare_controller(requests=[])

        async def is_running():
            return running

        async def request(path, data=None):
            controller.requests.append((path, data))
            return result if result is not None else RequestResult.success({})

        controller.isSunshineRunning_async = is_running
        controller._request_async = request
        return controller

    return _make


async def test_an_answered_request_means_the_credentials_work(checker):
    controller = checker()

    assert await controller.areCredentialsValid_async() is True
    assert controller.requests == [("/api/apps", None)]


async def test_a_rejected_request_means_they_do_not(checker):
    controller = checker(result=RequestResult.failure(RequestError.UNAUTHORIZED))

    assert await controller.areCredentialsValid_async() is False


async def test_without_a_running_sunshine_there_is_no_answer(checker):
    """Not False: the panel offers a login on False, and there is nothing wrong
    with the credentials of a Sunshine that is simply not running."""
    controller = checker(running=False)

    assert await controller.areCredentialsValid_async() is None
    assert controller.requests == []


async def test_any_other_failure_is_no_answer_either(checker):
    controller = checker(result=RequestResult.failure(RequestError.UNREACHABLE))

    assert await controller.areCredentialsValid_async() is None


# --- changing the password ----------------------------------------------------

@pytest.fixture
def password_setter(bare_controller):
    def _make(result):
        controller = bare_controller(authHeader="", requests=[])

        async def request(path, data=None):
            controller.requests.append((path, data))
            return result

        controller._request_async = request
        return controller

    return _make


async def test_a_new_password_is_sent_and_then_used(password_setter):
    """The header has to be updated in the same step: the old one stops working
    the moment Sunshine accepts the change."""
    controller = password_setter(RequestResult.success({"status": True}))

    assert await controller._setUser_async("decky_sunshine", "hunter2") is True
    path, data = controller.requests[0]
    assert path == "/api/password"
    assert data == {"newUsername": "decky_sunshine", "newPassword": "hunter2",
                    "confirmNewPassword": "hunter2"}
    assert controller.getCredentials() == {"username": "decky_sunshine",
                                           "password": "hunter2"}


async def test_the_current_login_is_sent_along_when_there_is_one(password_setter):
    controller = password_setter(RequestResult.success({"status": True}))

    await controller._setUser_async("new", "newpass", "old", "oldpass")

    _, data = controller.requests[0]
    assert (data["currentUsername"], data["currentPassword"]) == ("old", "oldpass")


async def test_half_a_current_login_is_still_sent(password_setter):
    """Sunshine decides whether it needs the current credentials, and it
    answers a half-filled pair with an error the caller can act on. Dropping
    them here instead would turn that into a silent "password changed"."""
    controller = password_setter(RequestResult.success({"status": True}))

    await controller._setUser_async("new", "newpass", "old", "")

    _, data = controller.requests[0]
    assert data["currentUsername"] == "old"


async def test_a_refused_change_is_told_apart_from_no_answer(password_setter, logger):
    """_initSunshine retries on "no answer" and gives up on "refused" - so the
    two may not collapse into one falsy value."""
    controller = password_setter(RequestResult.success({"status": False}))

    assert await controller._setUser_async("user", "pass") is False
    assert controller.authHeader == "", "nothing was changed, so nothing is remembered"
    assert "User was not changed" in logger.errors


async def test_no_answer_at_all_is_none(password_setter, logger):
    controller = password_setter(RequestResult.failure(RequestError.UNREACHABLE))

    assert await controller._setUser_async("user", "pass") is None
    assert "No response received while setting user" in logger.errors, \
        "and not the same line as a refusal - the caller treats the two differently"


# --- pairing ------------------------------------------------------------------

REQUEST_ID = "48055f59faed99e9e352c3440bdf8c3b"
PENDING = {"id": REQUEST_ID, "name": "roth", "address": "192.168.1.29"}


@pytest.fixture
def pin_api(bare_controller):
    """A controller whose /api/pin answers are scripted and whose calls are
    recorded with everything _request_async was handed."""

    def _make(answer=None):
        controller = bare_controller(requests=[])

        async def request(path, data=None, method=None, timeout=5):
            controller.requests.append({"path": path, "data": data,
                                        "method": method, "timeout": timeout})
            if path != "/api/pin":
                raise AssertionError(f"unexpected path {path}")
            return answer if answer is not None else RequestResult.success({"status": True})

        controller._request_async = request
        return controller

    return _make


async def test_the_pending_requests_are_what_sunshine_lists(pin_api):
    controller = pin_api(RequestResult.success({"pairings": [PENDING]}))

    assert await controller.getPendingPairings_async() == [PENDING]
    assert controller.requests == [{"path": "/api/pin", "data": None,
                                    "method": None, "timeout": 5}], \
        "a plain GET - a body would turn it into the POST that submits a PIN"


async def test_no_pending_request_is_an_empty_list_not_a_failure(pin_api):
    controller = pin_api(RequestResult.success({"pairings": []}))

    assert await controller.getPendingPairings_async() == []


async def test_pending_requests_that_cannot_be_read_are_no_answer(pin_api, logger):
    """An empty list would tell the user to start pairing on the client when
    they already have - the panel has to be able to say "could not read"."""
    controller = pin_api(RequestResult.failure(RequestError.UNREACHABLE))

    assert await controller.getPendingPairings_async() is None
    assert "Could not read the pending pairing requests" in logger.errors


async def test_an_answer_without_a_list_of_requests_is_no_answer(pin_api, logger):
    """What a Sunshine before 2026.914 or a changed API would look like."""
    controller = pin_api(RequestResult.success({"status": True}))

    assert await controller.getPendingPairings_async() is None
    assert "Could not read the pending pairing requests" in logger.errors


async def test_the_pin_goes_to_the_chosen_request(pin_api):
    controller = pin_api()

    assert await controller.pair_async(REQUEST_ID, "1234", "TV") is True
    assert controller.requests[0]["data"] == {"pairing_id": REQUEST_ID, "pin": "1234",
                                              "name": "TV"}
    assert controller.requests[0]["method"] is None


async def test_the_pin_request_outlasts_the_handshake(pin_api):
    """Sunshine holds the answer back until the client has finished pairing,
    for up to its ping_timeout - 10 s by default. Giving up before that reports
    a pairing as failed that then goes through."""
    controller = pin_api()

    await controller.pair_async(REQUEST_ID, "1234", "TV")

    assert controller.requests[0]["timeout"] > 10


async def test_a_pin_sunshine_did_not_accept_is_not_a_pairing(pin_api, logger):
    """A wrong PIN, a client that gave up, or a request that expired - Sunshine
    says false for all of them."""
    controller = pin_api(RequestResult.success({"status": False}))

    assert await controller.pair_async(REQUEST_ID, "9999", "TV") is False
    assert "Sunshine did not complete the pairing" in logger.infos


async def test_an_answer_without_a_status_is_not_a_pairing(pin_api):
    controller = pin_api(RequestResult.success({}))

    assert await controller.pair_async(REQUEST_ID, "1234", "TV") is False


async def test_a_pin_that_did_not_reach_sunshine_is_not_a_pairing(pin_api, logger):
    controller = pin_api(RequestResult.failure(RequestError.OTHER))

    assert await controller.pair_async(REQUEST_ID, "1234", "TV") is False
    assert "Failed to send PIN and client name to Sunshine" in logger.errors


@pytest.mark.parametrize("pairing_id, pin, name", [
    ("", "1234", "TV"), (REQUEST_ID, "", "TV"), (REQUEST_ID, "1234", ""),
])
async def test_an_incomplete_pairing_never_reaches_sunshine(pin_api, logger,
                                                            pairing_id, pin, name):
    controller = pin_api()

    assert await controller.pair_async(pairing_id, pin, name) is False
    assert controller.requests == []
    assert "No pairing request, pin or client name provided for pairing" in logger.infos


async def test_a_request_is_cancelled_by_its_id(pin_api):
    controller = pin_api()

    assert await controller.cancelPairing_async(REQUEST_ID) is True
    assert controller.requests[0]["data"] == {"pairing_id": REQUEST_ID}
    assert controller.requests[0]["method"] == "DELETE", \
        "a POST to /api/pin would submit a PIN instead"


async def test_a_request_sunshine_did_not_cancel_is_reported(pin_api, logger):
    """Typically one that expired or completed in the meantime."""
    controller = pin_api(RequestResult.success({"status": False}))

    assert await controller.cancelPairing_async(REQUEST_ID) is False
    assert f"Sunshine did not cancel pairing request {REQUEST_ID}" in logger.errors


async def test_a_cancel_without_a_status_is_not_a_cancel(pin_api):
    controller = pin_api(RequestResult.success({}))

    assert await controller.cancelPairing_async(REQUEST_ID) is False


async def test_a_cancel_that_did_not_reach_sunshine_is_reported(pin_api, logger):
    controller = pin_api(RequestResult.failure(RequestError.UNREACHABLE))

    assert await controller.cancelPairing_async(REQUEST_ID) is False
    assert f"Sunshine did not cancel pairing request {REQUEST_ID}" in logger.errors


async def test_a_cancel_without_a_request_never_reaches_sunshine(pin_api):
    controller = pin_api()

    assert await controller.cancelPairing_async("") is False
    assert controller.requests == []
