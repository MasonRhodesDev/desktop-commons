import copy
import unittest
from unittest import mock

from scripts import architecture


class MaturityTests(unittest.TestCase):
    def registry_with_maturity(self, maturity: str):
        original = {
            name: architecture.load(name)
            for name in (
                "repositories.toml",
                "surfaces.toml",
                "concerns.toml",
                "barriers.toml",
                "assertions.toml",
            )
        }
        patched = copy.deepcopy(original)
        patched["surfaces.toml"]["surface"][0]["maturity"] = maturity
        return mock.patch.object(architecture, "load", side_effect=patched.__getitem__)

    def test_registry_maturities_are_all_known(self) -> None:
        errors, _, _ = architecture.validate()
        self.assertFalse([error for error in errors if "maturity" in error])

    def test_unknown_maturity_is_an_error(self) -> None:
        with self.registry_with_maturity("experimental"):
            errors, _, _ = architecture.validate()
        self.assertTrue(
            any("unknown maturity: experimental" in error for error in errors)
        )

    def test_every_known_maturity_is_accepted(self) -> None:
        for maturity in architecture.MATURITY_IS_DEBT:
            with self.subTest(maturity=maturity), self.registry_with_maturity(maturity):
                errors, _, _ = architecture.validate()
                self.assertFalse([error for error in errors if "maturity" in error])

    def test_debt_table_follows_the_maturity_map(self) -> None:
        surfaces = architecture.load("surfaces.toml")["surface"]
        rendered = architecture.render_surfaces({"surfaces": surfaces})
        debt_section = rendered.split("## Architecture debt", 1)[1].split("\n## ", 1)[0]
        for surface in surfaces:
            listed = f"| {surface['id']} |" in debt_section
            self.assertEqual(
                listed, architecture.MATURITY_IS_DEBT[surface["maturity"]], surface["id"]
            )

    def test_unrecognised_maturity_renders_as_debt(self) -> None:
        surface = dict(architecture.load("surfaces.toml")["surface"][0])
        surface["maturity"] = "experimental"
        rendered = architecture.render_surfaces({"surfaces": [surface]})
        debt_section = rendered.split("## Architecture debt", 1)[1].split("\n## ", 1)[0]
        self.assertIn(f"| {surface['id']} |", debt_section)


if __name__ == "__main__":
    unittest.main()
