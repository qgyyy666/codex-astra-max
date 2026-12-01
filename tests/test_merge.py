import codecs
import tomllib
import unittest
from importlib.resources import files
from unittest.mock import patch

from tomlkit.toml_document import TOMLDocument

from codex_astra_max.merge import merge_config, merge_instructions


DATA = files("codex_astra_max").joinpath("data")
PROFILE = DATA.joinpath("profile.toml").read_text(encoding="utf-8")
POLICY = DATA.joinpath("policy.md").read_text(encoding="utf-8")
BEGIN = "<!-- codex-quality-defaults-v1:begin -->"
END = "<!-- codex-quality-defaults-v1:end -->"
BLOCK = f"{BEGIN}\nManaged instructions.\n{END}"


def parsed(blob):
    return tomllib.loads(blob.decode("utf-8-sig"))


class ConfigMergeTests(unittest.TestCase):
    def assert_profile_applied(self, result):
        actual = parsed(result)
        profile = tomllib.loads(PROFILE)
        for key, target in profile.items():
            if key not in ("agents", "tools"):
                self.assertEqual(actual[key], target)
                self.assertIs(type(actual[key]), type(target))
        for key, target in profile["agents"].items():
            self.assertEqual(actual["agents"][key], target)
            self.assertIs(type(actual["agents"][key]), type(target))
        self.assertEqual(actual["tools"]["web_search"]["context_size"], "high")
        self.assertEqual(merge_config(result, PROFILE), result)
        return actual

    def test_packaged_profile_creates_a_new_config(self):
        self.assertEqual(merge_config(None, PROFILE), PROFILE.encode())
        self.assert_profile_applied(merge_config(b"", PROFILE))

    def test_merge_preserves_user_config_and_comments(self):
        original = (
            "# Workspace settings\n"
            "model  = 'previous'    # Keep this comment\n"
            "approval_policy = 'on-request'\n"
            "sandbox_mode = 'workspace-write'\n"
            "[projects.demo]\n"
            "trust_level = 'trusted'\n"
            "[features]\n"
            "web_search_request = false # legacy fallback\n"
            "[agents]\n"
            "enabled = 1   # previously numeric\n"
            "custom = { trace = [true, 1, 1.0] }\n"
            "[tools.web_search]\n"
            "context_size  = 'low' # search preference\n"
            "[tools.render]\n"
            "theme = 'custom'\n"
        )
        result = merge_config(original.encode(), PROFILE)
        actual = self.assert_profile_applied(result)
        self.assertEqual(actual["sandbox_mode"], "workspace-write")
        self.assertEqual(actual["approval_policy"], "on-request")
        self.assertEqual(actual["projects"], {"demo": {"trust_level": "trusted"}})
        self.assertIs(actual["features"]["web_search_request"], False)
        self.assertEqual(actual["tools"]["render"], {"theme": "custom"})
        self.assertIn(b"# Workspace settings\n", result)
        self.assertIn(b"model  = 'gpt-6.2-astra'    # Keep this comment", result)
        self.assertIn(b"enabled = true   # previously numeric", result)
        self.assertIn(b"custom = { trace = [true, 1, 1.0] }", result)
        self.assertIn(b"context_size  = 'high' # search preference", result)

    def test_no_semantic_change_preserves_every_byte(self):
        original = codecs.BOM_UTF8 + (
            "# custom formatting\r\n'key' = 0x10 # comment\r\n\r\n"
            "table = { flag=true, exact = 'unchanged' }"
        ).encode()
        self.assertEqual(merge_config(original, "key=16\ntable.flag = true\n"), original)
        self.assertEqual(merge_config(b"# final comment", ""), b"# final comment")

    def test_existing_bom_and_crlf_apply_to_insertions(self):
        original = codecs.BOM_UTF8 + b"# keep\r\nmodel='old'\r\n[plugins.demo]\r\nname='demo'\r\n"
        result = merge_config(original, PROFILE)
        self.assert_profile_applied(result)
        self.assertTrue(result.startswith(codecs.BOM_UTF8 + b"# keep\r\n"))
        self.assertNotIn(b"\n", result.replace(b"\r\n", b""))
        self.assertIn(b"[plugins.demo]\r\nname='demo'\r\n", result)

    def test_existing_dotted_assignment_at_unterminated_eof(self):
        original = b"# Settings\r\ntools.web_search = { level=3 }"
        result = merge_config(original, PROFILE)
        actual = self.assert_profile_applied(result)
        self.assertEqual(actual["tools"]["web_search"]["level"], 3)
        self.assertFalse(result.endswith(b"\n"))
        self.assertNotIn(b"\n", result.replace(b"\r\n", b""))

    def test_dotted_inline_and_out_of_order_tables(self):
        variants = [
            "agents.default_subagent_model = 'old'\nkeep = 1\n"
            "agents.other = 'kept'\ntools.web_search.level = 2\n",
            "agents = { enabled=1, other = 'kept' } # inline table\nkeep = 1\n"
            "tools = { web_search = { level = 2 }, theme = 'neutral' }\n",
            "agents = { other = 'kept' }\nkeep = 1\n"
            "tools = { web_search.level=2, theme='neutral' } # inline dotted key\n",
            "keep = 1\n[agents.custom]\nname = 'optional'\n[plugins]\nenabled = false\n"
            "[agents]\nother = 'kept'\n[tools.web_search]\nlevel = 2\n",
        ]
        for original in variants:
            with self.subTest(original=original):
                actual = self.assert_profile_applied(merge_config(original.encode(), PROFILE))
                self.assertEqual(actual["keep"], 1)
                self.assertEqual(actual["agents"]["other"], "kept")
                self.assertEqual(actual["tools"]["web_search"]["level"], 2)

    def test_missing_subtable_after_dotted_key_does_not_capture_following_root_keys(self):
        original = b"tools.renders = 1\nkeep = 'root'\ntools.themes = 2\n"
        result = merge_config(original, PROFILE)
        actual = self.assert_profile_applied(result)
        self.assertEqual(actual["keep"], "root")
        self.assertEqual(actual["tools"]["renders"], 1)
        self.assertEqual(actual["tools"]["themes"], 2)
        self.assertIn(b"keep = 'root'\n", result)

    def test_legacy_agent_limit_migrates_in_place_using_its_original_syntax(self):
        canonical = "max_concurrent_threads_per_session"
        template = f"[agents]\n{canonical} = 16\n"
        for original, old_token, new_token in [
            ("[agents]\n 'max_threads'  =  8  # max_threads\n", "'max_threads'  =  8", f"'{canonical}'  =  16"),
            ('agents .  "max_threads"  = 8\nkeep="max_threads"', '"max_threads"  = 8', f'"{canonical}"  = 16'),
            ("agents = { max_threads=8, note='max_threads' } # keep\n", "max_threads=8", f"{canonical}=16"),
            ("[agents.role]\nname='max_threads'\n[other]\nmax_threads=8\n[agents]\nmax_threads = 16\n",
             "[agents]\nmax_threads", f"[agents]\n{canonical}"),
            ('[agents]\n"max_\\u0074hreads" = 8', '"max_\\u0074hreads" = 8', f'"{canonical}" = 16'),
        ]:
            with self.subTest(original=original):
                original = original.replace("\n", "\r\n")
                old_token = old_token.replace("\n", "\r\n")
                new_token = new_token.replace("\n", "\r\n")
                before = codecs.BOM_UTF8 + original.encode()
                result = merge_config(before, template)
                self.assertEqual(result, before.replace(old_token.encode(), new_token.encode(), 1))
                self.assertEqual(parsed(result)["agents"][canonical], 16)
                self.assertNotIn("max_threads", parsed(result)["agents"])
                self.assertEqual(merge_config(result, template), result)

    def test_duplicate_agent_limits_collapse_and_retain_comments(self):
        canonical = "max_concurrent_threads_per_session"
        for original in [
            f"[agents]\nmax_threads=6 # legacy setting\n{canonical}=6 # canonical setting\n",
            f"agents.max_threads=6  # legacy setting\nother=true\nagents.{canonical}=6 # canonical setting\n",
            f"agents = {{ max_threads=6, {canonical}=6, note='example' }} # legacy setting and canonical setting\n",
        ]:
            with self.subTest(original=original):
                result = merge_config(original.encode(), PROFILE)
                agents = self.assert_profile_applied(result)["agents"]
                self.assertNotIn("max_threads", agents)
                self.assertIn(b"legacy setting", result)
                self.assertIn(b"canonical setting", result)

    def test_conflicting_aliases_fail_and_out_of_scope_aliases_stay_put(self):
        canonical = "max_concurrent_threads_per_session"
        for legacy, current in [("3", "4"), ("true", "1")]:
            original = f"agents = {{ max_threads = {legacy}, {canonical} = {current} }}\n".encode()
            with self.subTest(original=original):
                with self.assertRaisesRegex(ValueError, r"Conflicting values for agents\.max_threads"):
                    merge_config(original, PROFILE)
                self.assertEqual(merge_config(original, ""), original)
        unrelated = b"[profiles.alternate.agents]\nmax_threads = 9 # other profile\n"
        result = merge_config(unrelated, PROFILE)
        self.assertIn(unrelated, result)
        self.assert_profile_applied(result)

    def test_nested_inline_with_quoted_dotted_path_segments(self):
        original = b"outer = { 'a.b' = { 'c.d'.user=1 } }  # keep\n"
        template = "[outer.'a.b'.'c.d']\nflag = true\n[outer.'a.b'.new]\nrate = 5\n"
        result = merge_config(original, template)
        nested = parsed(result)["outer"]["a.b"]
        self.assertEqual(nested, {"c.d": {"user": 1, "flag": True}, "new": {"rate": 5}})
        self.assertIn(b"'c.d'.user=1", result)
        self.assertTrue(result.endswith(b"  # keep\n"))
        self.assertEqual(merge_config(result, template), result)

    def test_type_sensitive_arrays_and_special_values(self):
        original = b"target = [1, [1.0]]\nnan_value = nan\nwhen = 2025-01-01T12:00:00+02:00\n"
        template = "target = [true, [1]]"
        result = merge_config(original, template)
        array = parsed(result)["target"]
        self.assertIs(array[0], True)
        self.assertIs(type(array[1][0]), int)
        self.assertIn(b"nan_value = nan\nwhen = 2025-01-01T12:00:00+02:00\n", result)
        self.assertEqual(merge_config(result, template), result)

    def test_incompatible_structures_and_invalid_inputs_raise(self):
        for original in (
            b"agents = false", b"[[agents]]\nk = 1", b"tools = { web_search = true }",
            b"[model]\nuser_key = true", b"model = [1, 2]", b"model = 1\nmodel = 2",
            b"\xff\xfe", b"broken = [",
        ):
            with self.subTest(original=original), self.assertRaises(ValueError):
                merge_config(original, PROFILE)
        with self.assertRaises(ValueError):
            merge_config(None, "unterminated = [")

    def test_validation_catches_type_changes_outside_the_profile(self):
        with patch.object(TOMLDocument, "as_string", return_value="target=true\nkeep=[1]\n"):
            with self.assertRaisesRegex(ValueError, "unrelated"):
                merge_config(b"target=false\nkeep=[true]\n", "target=true")


class InstructionMergeTests(unittest.TestCase):
    def test_new_file_uses_packaged_policy_and_legacy_markers(self):
        result = merge_instructions(None, POLICY)
        self.assertEqual(result, POLICY.encode())
        self.assertEqual(result.count(BEGIN.encode()), 1)
        self.assertEqual(result.count(END.encode()), 1)
        self.assertEqual(merge_instructions(result, POLICY), result)

    def test_replace_only_managed_block_with_existing_eols_and_bom(self):
        prefix = codecs.BOM_UTF8 + "Local instructions.\r\n\r\n".encode()
        suffix = "\r\n\r\nNotes in another language. ✓".encode()
        legacy = f"{BEGIN}\r\n以前的设置。\r\n{END}".encode()
        result = merge_instructions(prefix + legacy + suffix, f"Preface\n{BLOCK}\nAppendix\n")
        self.assertEqual(result, prefix + BLOCK.replace("\n", "\r\n").encode() + suffix)
        self.assertEqual(merge_instructions(result, BLOCK), result)

    def test_append_preserves_original_text_and_adapts_line_endings(self):
        for existing, separator in [
            (b"Existing", b"\n\n"),
            (b"Existing\n", b"\n"),
            (b"Existing\r\n", b"\r\n"),
            (b"Existing\r\n\r\n", b""),
            (b"", b""),
        ]:
            with self.subTest(existing=existing):
                result = merge_instructions(existing, BLOCK + "\n")
                newline = "\r\n" if b"\r\n" in existing else "\n"
                self.assertEqual(result, existing + separator + (BLOCK + "\n").replace("\n", newline).encode())
                self.assertEqual(merge_instructions(result, BLOCK), result)

    def test_noop_preserves_mixed_eols_and_unterminated_last_line(self):
        original = ("Local\r\n" + BLOCK.replace("\n", "\r\n", 1)).encode()
        self.assertEqual(merge_instructions(original, BLOCK + "\n"), original)

    def test_inline_marker_mentions_never_delimit_unrelated_text(self):
        note = f"An example starts with {BEGIN}.\nKeep this paragraph.\nIt ends with {END}.\n"
        result = merge_instructions(note.encode(), BLOCK)
        self.assertEqual(result, (note + "\n" + BLOCK).encode())
        self.assertEqual(merge_instructions(result, BLOCK), result)
        example = f"\n    {BEGIN}\n    Code sample.\n \t{END}\n"
        self.assertEqual(merge_instructions(example.encode(), BLOCK), (example + "\n" + BLOCK).encode())

    def test_fenced_examples_survive_appending_and_replacing_the_real_block(self):
        for opening, closing, indent in [
            ("```markdown", "```", ""), ("  ~~~~text", "  ~~~~", ""),
            ("````md", "`````", ""), ("- ```md", "  ```", "  "),
        ]:
            with self.subTest(opening=opening):
                example = f"{opening}\n{indent}{BEGIN}\n{indent}Example text.\n{indent}{END}\n{closing}\n"
                updated = merge_instructions(example.encode(), BLOCK)
                self.assertEqual(updated, (example + "\n" + BLOCK).encode())
                legacy = f"{example}\n{BEGIN}\nOld policy.\n{END}\nTail."
                expected = f"{example}\n{BLOCK}\nTail."
                self.assertEqual(merge_instructions(legacy.encode(), BLOCK), expected.encode())
                self.assertEqual(merge_instructions(updated, BLOCK), updated)
                with self.assertRaises(ValueError):
                    merge_instructions(None, example)
        with self.assertRaisesRegex(ValueError, "unclosed Markdown fence"):
            merge_instructions(f"```text\n{BEGIN}\n{END}\n".encode(), BLOCK)

    def test_reject_broken_or_ambiguous_markers_in_either_input(self):
        for text in (
            BEGIN, END, f"{END}\n{BEGIN}", f"{BEGIN}\n{BEGIN}\n{END}",
            f"{BEGIN}\n{END}\n{END}", BLOCK + BLOCK,
            "<!-- codex-quality-defaults-v1:beg", BLOCK + "\ncodex-quality-defaults-v1:end -->",
        ):
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    merge_instructions(text.encode(), BLOCK)
                with self.assertRaises(ValueError):
                    merge_instructions(b"existing", text)
        with self.assertRaises(ValueError):
            merge_instructions(None, "policy with no markers")
        with self.assertRaises(ValueError):
            merge_instructions(b"\xff", BLOCK)


if __name__ == "__main__":
    unittest.main()
