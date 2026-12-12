import json
from pathlib import Path
import runpy
import unittest
from urllib.parse import urlencode


module = runpy.run_path(str(Path(__file__).with_name("cloud-codearts-callback.py")))
complete_callback = module["complete_callback"]
continuation_result = module["continuation_result"]

PANEL_CALLBACK = "http://127.0.0.1:42633/oauth/callback"
PROVIDER_URL = "https://codearts.huaweicloud.com/portal/authorize?flow=test"
PANEL_HEADERS = {"Cookie": "test-session"}
STATE = "codearts_login_isolated_fixture"


def json_response(data, status=200):
    return status, "application/json", json.dumps(data).encode()


class CallbackTests(unittest.TestCase):
    def test_submits_final_code_with_original_flow_and_session(self):
        initial = PANEL_CALLBACK + "?" + urlencode({"secret": "test", "redirect": PROVIDER_URL})
        body = json.dumps({"state": STATE, "callbackUrl": initial}).encode()
        seen = []
        final_url = PANEL_CALLBACK + "?code=fixture"
        initial_reply = json_response({"success": True, "data": {"nextUrl": PROVIDER_URL}})
        final_reply = json_response({"success": True, "data": {"accepted": True}})

        def gateway(payload, headers):
            seen.append((json.loads(payload), headers))
            return initial_reply if len(seen) == 1 else final_reply

        def redirect(address):
            self.assertEqual(address.geturl(), PROVIDER_URL)
            return final_url

        self.assertEqual(complete_callback(body, PANEL_HEADERS, gateway, redirect), final_reply)
        self.assertEqual(seen, [
            ({"state": STATE, "callbackUrl": initial}, PANEL_HEADERS),
            ({"state": STATE, "callbackUrl": final_url}, PANEL_HEADERS),
        ])

    def test_rejects_untrusted_and_wrong_port_redirects_without_fetching_them(self):
        targets = (
            "https://codearts.huaweicloud.com.evil.invalid/portal/authorize",
            "http://127.0.0.1:42634/oauth/callback?code=fixture",
            "https://codearts.huaweicloud.com:444/portal/authorize",
            PANEL_CALLBACK + "?code=fixture&code=other",
        )
        for target in targets:
            with self.subTest(target=target):
                fetched = []
                self.assertIsNone(continuation_result(
                    PROVIDER_URL, 42633, lambda address: fetched.append(address.geturl()) or target
                ))
                self.assertEqual(fetched, [PROVIDER_URL])

    def test_falls_back_to_manual_path_and_does_not_fetch_unauthorized_requests(self):
        initial = PANEL_CALLBACK + "?" + urlencode({"secret": "test", "redirect": PROVIDER_URL})
        body = json.dumps({"state": STATE, "callbackUrl": initial}).encode()
        manual = json_response({"success": True, "data": {"nextUrl": PROVIDER_URL}})
        rejected = json_response({"success": False}, 401)

        def forbidden_outbound(_address):
            self.fail("An unauthenticated request triggered an outbound fetch")

        self.assertEqual(complete_callback(body, PANEL_HEADERS, lambda *_: manual, lambda _: None), manual)
        self.assertEqual(complete_callback(body, {}, lambda *_: rejected, forbidden_outbound), rejected)


if __name__ == "__main__":
    unittest.main()
