"""0.4.1: 压榨界难度跟随竞技场（grind_follow_arena）的离线回归；不联网、不读真实配置。"""
import json
import unittest
from unittest.mock import Mock

import test_hv040 as _base


class GrindPolicy(unittest.TestCase):
    setUp = _base.Offline.setUp
    def _opts(self, follow):
        h = self.h
        h._state['options']['grind_follow_arena'] = follow
        h._bot.req.side_effect = None
        h.set_difficulty = Mock(side_effect=lambda n: h._bot.req('')[0] if False else max(h._avail_difficulties(h._bot.req(''))))
        return h

    def test_default_follows_arena_memory(self):
        h = self.h
        self.assertIs(h.OPTIONS['grind_follow_arena'], True)
        self.assertIs(h._state['options']['grind_follow_arena'], True)
        self.assertIs(h._new_acct_state()['options']['grind_follow_arena'], True)

    def test_follow_uses_arena_diff_and_switches_game(self):
        h = self.h
        h._state['options']['grind_follow_arena'] = True
        h._totals['arena_diff'] = 3
        h._bot.req.side_effect = None
        h._bot.req.return_value = ('<input name="difflevel" value="3"><input name="difflevel" value="5" checked>')
        h.set_difficulty = Mock(return_value=5)
        self.assertEqual(h._ensure_grind_difficulty(), 3)
        h.set_difficulty.assert_called_once_with(3)
        self.assertEqual(h._totals['arena_diff'], 3)

    def test_follow_already_on_that_difficulty_no_post(self):
        h = self.h
        h._state['options']['grind_follow_arena'] = True
        h._totals['arena_diff'] = 4
        h._bot.req.side_effect = None
        h._bot.req.return_value = '<input name="difflevel" value="4" checked><input name="difflevel" value="5">'
        h.set_difficulty = Mock()
        self.assertEqual(h._ensure_grind_difficulty(), 4)
        h.set_difficulty.assert_not_called()

    def test_follow_missing_memory_uses_current_then_raises_when_unknown(self):
        h = self.h
        h._state['options']['grind_follow_arena'] = True
        h._bot.req.side_effect = None
        h._bot.req.return_value = '<input name="difflevel" value="3" checked>'
        h.set_difficulty = Mock()
        self.assertEqual(h._ensure_grind_difficulty(), 3)
        h.set_difficulty.assert_not_called()
        h._bot.req.return_value = ''
        with self.assertRaises(RuntimeError):
            h._ensure_grind_difficulty()

    def test_follow_unavailable_arena_diff_fails_closed(self):
        h = self.h
        h._state['options']['grind_follow_arena'] = True
        h._totals['arena_diff'] = 6
        h._bot.req.side_effect = None
        h._bot.req.return_value = '<input name="difflevel" value="5" checked>'
        h.set_difficulty = Mock()
        with self.assertRaises(RuntimeError):
            h._ensure_grind_difficulty()
        h.set_difficulty.assert_not_called()

    def test_off_mode_still_picks_highest(self):
        h = self.h
        h._state['options']['grind_follow_arena'] = False
        h._totals['arena_diff'] = 3
        h._bot.req.side_effect = None
        h._bot.req.return_value = '<input name="difflevel" value="3" checked><input name="difflevel" value="5">'
        h.set_difficulty = Mock(return_value=5)
        self.assertEqual(h._ensure_grind_difficulty(), 5)
        h.set_difficulty.assert_called_once_with(5)
        self.assertEqual(h._totals['arena_diff'], 3)

    def test_switch_persists_and_reloads(self):
        h = self.h
        h.OPTIONS['grind_follow_arena'] = False
        h._save_options()
        cfg = json.loads((h.HERE / 'config.json').read_text())
        self.assertIs(cfg['options']['grind_follow_arena'], False)
        h.OPTIONS['grind_follow_arena'] = True
        h._save_options()
        self.assertIs(json.loads((h.HERE / 'config.json').read_text())['options']['grind_follow_arena'], True)

    def test_panel_button_wired(self):
        h = self.h
        page = h.PAGE
        self.assertIn('id="sw-grind-follow"', page)
        self.assertIn('压榨界跟随竞技场难度', page)
        self.assertIn("$('sw-grind-follow').onclick", page)
        self.assertIn('grind_follow_arena:b.classList.contains', page)
        self.assertIn("$('sw-grind-follow').classList.toggle('on',d.options.grind_follow_arena", page)
        self.assertIn('function grindPolicyLabel', page)
        self.assertIn('grindPolicyLabel(a,d.options)', page)
        self.assertNotIn('每场只用最高可选难度', page)

    def test_log_does_not_hardcode_highest(self):
        h = self.h
        consts = ' '.join(str(c) for c in h.run_grindfest.__code__.co_consts if isinstance(c, str))
        self.assertNotIn('已确认最高档', consts)
        self.assertIn('难度', consts)


if __name__ == '__main__':
    unittest.main()
