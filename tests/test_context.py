import unittest

from scripts import hm_context

VALID = {"HM_MODE": "run", "HM_VIM_A": "cp=10.7.230.104", "HM_VIM_B": "ho=10.7.230.106",
         "HM_COLLECTOR_ADDRESS": "10.7.230.214/24", "GITHUB_RUN_ID": "123", "GITHUB_RUN_ATTEMPT": "1"}


class ContextTests(unittest.TestCase):
    def test_a_valid_request_becomes_the_context_with_the_documented_defaults(self):
        context = hm_context.build(VALID)
        self.assertEqual(context["vims"], [{"name": "cp", "ip": "10.7.230.104", "alias": "vim-a"},
                                           {"name": "ho", "ip": "10.7.230.106", "alias": "vim-b"}])
        self.assertEqual(context["collector"], {"address": "10.7.230.214/24", "ip": "10.7.230.214", "port": 8080,
                                                "url": "http://10.7.230.214:8080"})
        self.assertEqual((context["imsi"], context["plmn"], context["cycles"], context["dwell_s"], context["report_interval_ms"],
                          context["attach_timeout_s"], context["keep_resources"], context["cluster_user"], context["mode"]),
                         ("imsi-208930000000101", "20893", 2, 30, 500, 180, False, "packer", "run"))
        self.assertEqual(context["run"], {"id": "123", "attempt": "1", "experiment_id": "ho-123"})

    def test_every_bad_value_is_named_in_one_error(self):
        bad = dict(VALID, HM_MODE="later", HM_VIM_B="cp=10.7.230.104", HM_COLLECTOR_ADDRESS="10.7.230.214",
                   HM_IMSI="imsi-208940000000101", HM_CYCLES="0", HM_DWELL_S="3", HM_REPORT_INTERVAL_MS="50",
                   HM_ATTACH_TIMEOUT_S="9999", HM_KEEP_RESOURCES="maybe", HM_CLUSTER_USER="root;id")
        with self.assertRaises(hm_context.ContextError) as caught:
            hm_context.build(bad)
        message = str(caught.exception)
        for name in ("mode", "vim_b: the second VIM needs its own address", "vim_b: the second VIM needs its own name", "collector_address", "imsi", "cycles", "dwell_s", "report_interval_ms",
                     "attach_timeout_s", "keep_resources", "cluster_user"):
            self.assertIn(name, message)

    def test_a_vim_is_its_name_and_its_address(self):
        for text in ("10.7.230.104", "cp=", "=10.7.230.104", "CP=10.7.230.104", "cp=10.7.230", "cp=10.7.230.104=x"):
            with self.subTest(text=text):
                with self.assertRaisesRegex(hm_context.ContextError, "vim_a: name=address"):
                    hm_context.build(dict(VALID, HM_VIM_A=text))

    def test_the_collector_must_be_a_third_address_on_the_lan(self):
        for address in ("10.7.230.104/24", "10.7.231.214/24", "10.7.230.0/24", "10.7.230.255/24"):
            with self.subTest(address=address):
                with self.assertRaisesRegex(hm_context.ContextError, "collector_address"):
                    hm_context.build(dict(VALID, HM_COLLECTOR_ADDRESS=address))

    def test_cleanup_needs_only_the_vims(self):
        context = hm_context.build({"HM_MODE": "cleanup", "HM_VIM_A": "cp=10.7.230.104", "HM_VIM_B": "ho=10.7.230.106"})
        self.assertEqual((context["mode"], context["collector"]), ("cleanup", None))

    def test_check_mode_needs_the_collector_like_a_run(self):
        self.assertEqual(hm_context.build(dict(VALID, HM_MODE="check"))["mode"], "check")
        with self.assertRaisesRegex(hm_context.ContextError, "collector_address"):
            hm_context.build(dict(VALID, HM_MODE="check", HM_COLLECTOR_ADDRESS=""))

    def test_only_validated_values_are_exported_to_later_steps(self):
        lines = hm_context.exports(hm_context.build(VALID))
        self.assertEqual(lines, ["HM_VIM_A_IP=10.7.230.104", "HM_VIM_B_IP=10.7.230.106", "HM_CLUSTER_USER=packer"])


if __name__ == "__main__":
    unittest.main()
