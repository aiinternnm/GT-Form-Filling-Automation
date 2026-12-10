"""Several Gemini API keys: the next key takes over when one key's quota is reached."""

from __future__ import annotations

import os
import sys
import time
import types
from pathlib import Path

import pytest

from processing import gemini_extractor as gx
from processing.models import ExtractedDocument

QUOTA = (
    "429 RESOURCE_EXHAUSTED. {'error': {'message': 'You exceeded your current quota', "
    "'details': [{'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '8436s'}]}}"
)


class FakeApi:
    """A fake google-genai: behaviour per API key, every call recorded as (key, model)."""

    def __init__(self, behaviour: dict[str, object]):
        self.behaviour = behaviour
        self.calls: list[tuple[str, str]] = []
        outer = self

        class Client:
            def __init__(self, api_key=None, **_):
                self.api_key = api_key
                self.models = self

            def generate_content(self, model, contents, config):
                outer.calls.append((self.api_key, model))
                what = outer.behaviour.get(self.api_key, "ok")
                if isinstance(what, Exception):
                    raise what
                return types.SimpleNamespace(parsed=gx.GResult(orders=[]), usage_metadata=None, text="")

        self.Client = Client
        self.types = types.SimpleNamespace(
            HttpOptions=lambda **kw: kw,
            GenerateContentConfig=lambda **kw: kw,
            ThinkingConfig=lambda **kw: kw,
            Part=types.SimpleNamespace(from_bytes=lambda **kw: kw),
        )


@pytest.fixture
def api(monkeypatch):
    import google

    def install(behaviour, keys=("k1", "k2", "k3")):
        fake = FakeApi(behaviour)
        module = types.ModuleType("google.genai")
        module.Client = fake.Client
        module.types = fake.types
        monkeypatch.setitem(sys.modules, "google.genai", module)
        monkeypatch.setitem(sys.modules, "google.genai.types", fake.types)
        monkeypatch.setattr(google, "genai", module, raising=False)
        for name in list(os.environ):
            if name.upper().startswith(("GEMINI_API_KEY", "GOOGLE_API_KEY")):
                monkeypatch.delenv(name)
        for number, key in enumerate(keys, start=1):
            monkeypatch.setenv(f"GEMINI_API_KEY_{number}", key)
        monkeypatch.setattr(gx.time, "sleep", lambda seconds: None)
        monkeypatch.setenv("GEMINI_MODEL", "m1")
        monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "m2")
        return fake

    return install


def _doc():
    return ExtractedDocument(path=Path("a.eml"), file_type="eml", text="x", metadata={})


def test_keys_are_read_from_every_supported_setting(monkeypatch):
    for name in list(os.environ):
        if name.upper().startswith(("GEMINI_API_KEY", "GOOGLE_API_KEY")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GEMINI_API_KEY_2", "b")
    monkeypatch.setenv("GEMINI_API_KEY_10", "d")
    monkeypatch.setenv("GEMINI_API_KEY_1", "a")
    monkeypatch.setenv("GEMINI_API_KEYS", "x, y ,a")  # 'a' repeats key 1: dropped
    monkeypatch.setenv("GOOGLE_API_KEY", "g")
    assert gx.api_keys() == ["x", "y", "a", "b", "d", "g"]
    assert [name for name, _ in gx.api_key_slots()][:2] == ["GEMINI_API_KEYS[1]", "GEMINI_API_KEYS[2]"]
    assert gx.api_key() == "x"


def test_next_key_answers_when_the_first_keys_quota_is_reached(api):
    fake = api({"k1": RuntimeError(QUOTA)})
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls == [("k1", "m1"), ("k2", "m1")]  # same model, next key: no downgrade


def test_exhausted_key_is_skipped_by_later_calls_and_runs(api):
    fake = api({"k1": RuntimeError(QUOTA)})
    gx.call_gemini([_doc()], raw_dir=None)
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls == [("k1", "m1"), ("k2", "m1"), ("k2", "m1")]  # k1 is not tried again
    # a new process reads the remembered state from disk
    gx._dead_keys.clear()
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls[-1] == ("k2", "m1") and ("k1", "m1") not in fake.calls[3:]
    assert "k1" not in gx._state_path().read_text(encoding="utf-8")  # only fingerprints on disk


def test_exhaustion_lasts_only_as_long_as_the_api_says(api):
    fake = api({"k1": RuntimeError(QUOTA)})
    gx.call_gemini([_doc()], raw_dir=None)
    state = gx._load_state()
    (entry,) = state.values()
    assert entry["until"] == pytest.approx(time.time() + 8436 + 30, abs=60)
    entry["until"] = time.time() - 1  # the quota came back
    gx._save_state(state)
    fake.behaviour["k1"] = "ok"
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls[-1] == ("k1", "m1")  # the quota came back: first key again


def test_a_weaker_model_is_used_only_after_every_key_failed_on_the_better_one(api):
    fake = api({k: RuntimeError(QUOTA) for k in ("k1", "k2", "k3")})
    with pytest.raises(gx.GeminiUnavailable):
        gx.call_gemini([_doc()], raw_dir=None)
    assert [call for call in fake.calls] == [
        ("k1", "m1"), ("k2", "m1"), ("k3", "m1"), ("k1", "m2"), ("k2", "m2"), ("k3", "m2"),
    ]
    # everything is exhausted now: no further network calls, and the message says so
    before = len(fake.calls)
    with pytest.raises(gx.GeminiUnavailable, match="out of quota"):
        gx.call_gemini([_doc()], raw_dir=None)
    assert len(fake.calls) == before


def test_overload_waits_once_then_gives_other_keys_a_single_try(api):
    fake = api({k: RuntimeError("503 UNAVAILABLE. high demand") for k in ("k1", "k2", "k3")})
    with pytest.raises(gx.GeminiUnavailable):
        gx.call_gemini([_doc()], raw_dir=None)
    # the better model: first key retried twice, a second key one try, then the model is skipped
    # (overload is the model's, not the key's). The last model gets every key.
    assert fake.calls == [("k1", "m1")] * 3 + [("k2", "m1")] + [("k1", "m2")] * 3 + [
        ("k2", "m2"), ("k3", "m2"),
    ]


def test_an_overloaded_model_is_skipped_for_the_next_file_too(api):
    fake = api({"k1": RuntimeError("503 UNAVAILABLE"), "k2": RuntimeError("503 UNAVAILABLE")})
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls == [("k1", "m1")] * 3 + [("k2", "m1")] + [("k1", "m2")] * 3 + [
        ("k2", "m2"), ("k3", "m2"),
    ]  # k3 answered, on the weaker model
    # m1 was overloaded on two keys a moment ago: the next file does not wait it out again
    fake.calls.clear()
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls[0][1] == "m2"
    # an overloaded key is not remembered as exhausted (no quota state was written)
    assert not [name for name in gx._load_state() if name.endswith("|m2")]


def test_a_failure_that_took_its_whole_deadline_is_not_retried_on_the_same_key(api, monkeypatch):
    fake = api({k: RuntimeError("504 DEADLINE_EXCEEDED. Deadline expired") for k in ("k1", "k2", "k3")})
    clock = iter(x * 60.0 for x in range(0, 1000))  # every look at the clock is a minute later
    monkeypatch.setattr(gx, "_clock", lambda: next(clock))
    monkeypatch.setenv("GEMINI_TIME_BUDGET_SECONDS", "0")
    with pytest.raises(gx.GeminiUnavailable):
        gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls == [("k1", "m1"), ("k2", "m1"), ("k1", "m2"), ("k2", "m2"), ("k3", "m2")]


def test_each_attempt_is_given_a_deadline_within_the_budget(api, monkeypatch):
    seen = []
    fake = api({})
    original = fake.types.GenerateContentConfig
    fake.types.GenerateContentConfig = lambda **kw: (seen.append(kw["http_options"]), original(**kw))[1]
    gx.call_gemini([_doc()], raw_dir=None)
    assert seen and 45_000 <= seen[0]["timeout"] <= gx.REQUEST_TIMEOUT_SECONDS * 1000


def test_the_weakest_model_is_still_tried_after_the_budget_ran_out(api, monkeypatch):
    fake = api({"k1": RuntimeError("503 UNAVAILABLE. high demand"), "k2": RuntimeError("503 UNAVAILABLE")})
    now = [0.0]
    monkeypatch.setattr(gx, "_clock", lambda: now[0])
    inner = fake.Client.generate_content

    def slow(self, model, contents, config):  # a call on the better model takes 300 s: past the budget
        now[0] += 300 if model == "m1" else 1
        return inner(self, model, contents, config)

    fake.Client.generate_content = slow
    monkeypatch.setenv("GEMINI_TIME_BUDGET_SECONDS", "240")
    gx.call_gemini([_doc()], raw_dir=None)  # answered by k3: the budget never blocks the last model
    assert fake.calls[0] == ("k1", "m1") and fake.calls[-1] == ("k3", "m2")


def test_a_bad_request_is_not_repeated_on_other_keys(api):
    fake = api({k: RuntimeError("400 INVALID_ARGUMENT. bad request") for k in ("k1", "k2", "k3")})
    with pytest.raises(gx.GeminiUnavailable):
        gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls == [("k1", "m1"), ("k1", "m2")]


def test_a_rejected_key_is_set_aside_and_the_next_key_is_used(api):
    fake = api({"k1": RuntimeError("400 INVALID_ARGUMENT. API key not valid. Please pass a valid API key.")})
    gx.call_gemini([_doc()], raw_dir=None)
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls == [("k1", "m1"), ("k2", "m1"), ("k2", "m1")]


@pytest.mark.parametrize(
    "error",
    [
        "400 INVALID_ARGUMENT. API key expired. Please renew the API key.",
        "403 PERMISSION_DENIED. Your API key was reported as leaked.",
        "401 UNAUTHENTICATED. Request had invalid authentication credentials.",
        "403 PERMISSION_DENIED. Consumer 'api_key:x' has been suspended.",
    ],
)
def test_expired_or_broken_keys_are_all_recognised(api, error):
    fake = api({"k1": RuntimeError(error)})
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls == [("k1", "m1"), ("k2", "m1")]
    assert gx._key_id("k1") in gx._dead_keys


def test_a_rejected_key_stays_out_in_later_runs_until_rechecked_or_replaced(api, monkeypatch, capsys):
    fake = api({"k1": RuntimeError("400 INVALID_ARGUMENT. API key expired.")})
    gx.call_gemini([_doc()], raw_dir=None)
    out = capsys.readouterr().out
    assert "GEMINI_API_KEY_1 was rejected" in out and "k1" not in out.replace("GEMINI_API_KEY_1", "")
    gx.call_gemini([_doc()], raw_dir=None)
    assert capsys.readouterr().out == ""  # reported once per run, not on every call
    assert fake.calls == [("k1", "m1"), ("k2", "m1"), ("k2", "m1")]

    # a new run (fresh process memory) reads the remembered rejection from disk: key 2 is primary
    gx._dead_keys.clear()
    gx._warned.clear()
    fake.calls.clear()
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls == [("k2", "m1")]

    # after the recheck time the key gets one more chance (it may have been renewed)
    state = gx._load_state()
    state[f"dead|{gx._key_id('k1')}"]["until"] = time.time() - 1
    gx._save_state(state)
    gx._dead_keys.clear()
    fake.behaviour["k1"] = "ok"
    fake.calls.clear()
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls == [("k1", "m1")]

    # a different key put into .env is a new key: tried at once, even inside the recheck window
    fake.behaviour["k1"] = RuntimeError("400 INVALID_ARGUMENT. API key expired.")
    gx.reset_key_state()
    gx.call_gemini([_doc()], raw_dir=None)
    monkeypatch.setenv("GEMINI_API_KEY_1", "k1-renewed")
    fake.behaviour["k1-renewed"] = "ok"
    fake.calls.clear()
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls == [("k1-renewed", "m1")]


def test_all_keys_rejected_gives_a_clear_message_without_network_calls(api):
    msg = "400 INVALID_ARGUMENT. API key expired."
    fake = api({k: RuntimeError(msg) for k in ("k1", "k2", "k3")})
    with pytest.raises(gx.GeminiUnavailable):
        gx.call_gemini([_doc()], raw_dir=None)
    before = len(fake.calls)
    with pytest.raises(gx.GeminiUnavailable, match="rejected"):
        gx.call_gemini([_doc()], raw_dir=None)
    assert len(fake.calls) == before


def test_daily_limit_sets_a_key_aside_before_the_api_refuses(api, monkeypatch):
    monkeypatch.setenv("GEMINI_KEY_DAILY_LIMIT", "2")
    fake = api({})
    for _ in range(5):
        gx.call_gemini([_doc()], raw_dir=None)
    assert [key for key, _ in fake.calls] == ["k1", "k1", "k2", "k2", "k3"]
    monkeypatch.setenv("GEMINI_KEY_DAILY_LIMIT", "0")  # off: the first key answers again
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls[-1][0] == "k1"


def test_daily_limit_counter_starts_over_on_a_new_pacific_day(api, monkeypatch):
    monkeypatch.setenv("GEMINI_KEY_DAILY_LIMIT", "1")
    fake = api({})
    gx.call_gemini([_doc()], raw_dir=None)
    gx.call_gemini([_doc()], raw_dir=None)
    assert [key for key, _ in fake.calls] == ["k1", "k2"]
    monkeypatch.setattr(gx, "_pacific_day", lambda now=None: "2099-01-01")
    gx.call_gemini([_doc()], raw_dir=None)
    assert fake.calls[-1][0] == "k1"


def test_retry_delay_is_read_from_the_error_text():
    assert gx._retry_seconds(QUOTA) == 8436
    assert gx._retry_seconds("Please retry in 1h19m3.7s.") == pytest.approx(4743.7)
    assert gx._retry_seconds("Please retry in 20.5s") == pytest.approx(20.5)
    assert gx._retry_seconds("no hint") == 900


def test_a_key_never_appears_in_the_failure_message(api):
    secret = "AIzaSyVERYSECRETKEY"
    api({secret: RuntimeError(f"500 boom for key={secret}")}, keys=(secret,))
    with pytest.raises(gx.GeminiUnavailable) as caught:
        gx.call_gemini([_doc()], raw_dir=None)
    assert secret not in str(caught.value)
    assert "***" in str(caught.value)


def test_time_budget_stops_the_rotation_when_gemini_is_down_for_a_long_time(api, monkeypatch):
    fake = api({k: RuntimeError("503 UNAVAILABLE. high demand") for k in ("k1", "k2", "k3")})
    clock = iter(range(0, 10_000, 100))  # every look at the clock is 100 s later
    monkeypatch.setattr(gx, "_clock", lambda: next(clock))
    monkeypatch.setenv("GEMINI_TIME_BUDGET_SECONDS", "240")
    with pytest.raises(gx.GeminiUnavailable, match="time budget of 240 s"):
        gx.call_gemini([_doc()], raw_dir=None)
    assert len(fake.calls) < 6  # far fewer attempts than the 10 of a full rotation


def test_time_budget_zero_means_no_limit(api, monkeypatch):
    fake = api({k: RuntimeError("503 UNAVAILABLE. high demand") for k in ("k1", "k2", "k3")})
    monkeypatch.setattr(gx, "_clock", lambda: 10 ** 9)
    monkeypatch.setenv("GEMINI_TIME_BUDGET_SECONDS", "0")
    with pytest.raises(gx.GeminiUnavailable):
        gx.call_gemini([_doc()], raw_dir=None)
    assert len(fake.calls) == 9  # the whole rotation ran (a model overloaded on two keys is skipped)
