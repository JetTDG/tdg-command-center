import importlib.util
from pathlib import Path
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_addendum_links.py"
spec = importlib.util.spec_from_file_location("addendum_source_guard", SCRIPT)
assert spec and spec.loader
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class AddendumSourceGuardTest(unittest.TestCase):
    def test_current_source_passes(self):
        module.check(Path(__file__).resolve().parents[1])

    def test_old_google_link_and_generic_link_fail(self):
        source = (Path(__file__).resolve().parents[1] / "app/static/tdg_knowledge_base.txt").read_text()
        for changed in (source.replace("/addendum-desk/new?side=buyer", "/addendum-desk/new", 1),
                        source.replace("/addendum-desk/new?side=seller", "/addendum-desk/new", 1),
                        source.replace("https://app.getjetai.com/addendum-desk/new?side=buyer",
                                       "https://docs.google.com/forms/d/1yuGQVA-SZa-bAMyvdrYnop2DP5ioiKSljJgeH7EUsDk/viewform", 1)):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "app/static/tdg_knowledge_base.txt"
                path.parent.mkdir(parents=True)
                path.write_text(changed)
                with self.assertRaises(ValueError):
                    module.check(Path(tmp))


if __name__ == "__main__":
    unittest.main()
