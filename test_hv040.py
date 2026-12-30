"""Policy regression tests. Run offline next to hv_panel.py: python3 -B -m unittest test_hv040."""
from types import ModuleType
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = Path(tmp.name)
        (p / 'config.json').write_text('{}', encoding='utf8')
        self.h = h = ModuleType('hv_offline_test')
        h.__file__ = str(p / 'hv_panel.py')
        net = patch('socket.socket.connect', side_effect=AssertionError('network forbidden'))
        net.start()
        self.addCleanup(net.stop)
        code = globals().get('PANEL_SRC') or Path(__file__).with_name('hv_panel.py').read_text(encoding='utf8')
        exec(compile(code, h.__file__, 'exec'), vars(h))
        h._state = h._new_acct_state()
        h._stop = {'main': False}
        h._bot = Mock()
        h._bot.req.side_effect = AssertionError('unexpected request')
        h.send_event = Mock()
        h.send_report = Mock()
        h.trigger_dawn = Mock()

    def test_credit_drops_and_not_fake_materials(self):
        h = self.h
        got = h.parse_results(['You found [77 Credits]', 'Bonus! [25 Credits]', 'You got [19 Credits]'])
        self.assertEqual(got, (121, 0))
        self.assertEqual(h._cycle['drops'], 0)
        self.assertEqual(h._totals['credits'], 121)
        h._totals['last_balance'] = 500
        h._ledger({'credits': 621})
        self.assertEqual(h._totals['credits'], 121)
        h.parse_results(['You gain 500 Credits!', 'You gain 500 EXP!'])
        self.assertEqual((h._cycle['cr'], h._cycle['exp']), (621, 500))

    def test_classify_before_translation(self):
        h = self.h
        h.ZH_NAMES['Superior Rapier of Slaughter'] = '上等西洋剑·杀戮'
        h.parse_results(['You found [Superior Rapier of Slaughter]', 'You found [Scrap Leather]',
                         'You found [Average Chain Sabatons]'])
        self.assertEqual(h._drops['items']['上等西洋剑·杀戮']['type'], '装备')
        rows = h._drops['items'].values()
        self.assertEqual(sorted(r['type'] for r in rows), ['材料', '装备', '装备'])

    def test_final_log_not_counted_twice(self):
        # Inspect the transition branch without creating a session or running any fight.
        import ast
        code = globals().get('PANEL_SRC') or Path(__file__).with_name('hv_panel.py').read_text(encoding='utf8')
        fight = next(n for n in ast.parse(code).body if getattr(n, 'name', None) == 'fight')
        parses = [n for n in ast.walk(fight) if isinstance(n, ast.Call) and getattr(n.func,'id',None) == 'parse_results']
        self.assertEqual(len(parses), 1)
        self.assertTrue(any(isinstance(n, ast.If) and ast.unparse(n.test) == 'm2' and parses[0] in ast.walk(n)
                            for n in ast.walk(fight)))

    def test_difficulty_only_available(self):
        h = self.h
        fragment = ('<input checked name="difflevel" value="4">'
                    "<input value='5' name='difflevel' type='radio'>"
                    '<input name="difflevel" value="6" disabled>'
                    '<input name="difflevel" value="7" aria-disabled="true">')
        self.assertEqual(h._avail_difficulties(fragment), [4, 5])
        self.assertEqual(h.get_difficulty(fragment), 4)

    def test_grind_fails_closed(self):
        h = self.h
        h._state['options']['grind_follow_arena'] = False
        h._bot.req.side_effect = None
        h._bot.req.return_value = '<input name="difflevel" value="1" checked><input name="difflevel" value="5">'
        h.set_difficulty = Mock(side_effect=RuntimeError('not confirmed'))
        with self.assertRaises(RuntimeError):
            h._ensure_grind_difficulty()
        h._bot.req.return_value = ''
        with self.assertRaises(RuntimeError):
            h._ensure_grind_difficulty()

    def test_grind_new_unlock_no_arena_override(self):
        h = self.h
        h._state['options']['grind_follow_arena'] = False
        h._totals['arena_diff'] = 4
        h._bot.req.side_effect = None
        h._bot.req.return_value = '<input name="difflevel" value="5" checked>'
        h.set_difficulty = Mock(return_value=6)
        self.assertEqual(h._ensure_grind_difficulty(), 5)
        h.set_difficulty.assert_not_called()
        h._bot.req.return_value += '<input name="difflevel" value="6">'
        self.assertEqual(h._ensure_grind_difficulty(), 6)
        h.set_difficulty.assert_called_once_with(6)
        self.assertEqual(h._totals['arena_diff'], 4)

    def test_rejected_difficulty_not_reported_as_applied(self):
        h = self.h
        h._bot.req.side_effect = None
        h._bot.req.return_value = '<input name="difflevel" value="4" checked><input name="difflevel" value="5">'
        with self.assertRaises(RuntimeError):
            h.set_difficulty(5)
        self.assertIsNone(h._state['stats']['difficulty'])

    def test_equal_keeps_current(self):
        h = self.h
        x = {'id':'1','type':'Plate Armor','quality':3,'text':'Plate Helmet'}
        y = dict(x,id='2')
        eq, spare = h._gear_rows_for_slot(13,[x,y],'2',65)
        self.assertNotIn('建议换装', eq[0]['advice'])
        self.assertEqual(h._pick_gear(13,[x,y],'2')['id'], '2')

    def test_only_rapier_and_shield(self):
        h = self.h
        items = [{'id':'1','type':'Club','quality':8}, {'id':'2','type':'Rapier','quality':2},
                 {'id':'3','type':'Kite Shield','quality':3}]
        self.assertTrue(hasattr(h, '_pick_gear'))
        self.assertEqual(h._pick_gear(1,items,'1')['id'], '2')
        self.assertEqual(h._pick_gear(2,items,'1')['id'], '3')
        self.assertIsNone(h._pick_gear(1,[items[0]],None))
        self.assertIsNone(h._pick_gear(2,[items[1]],None))

    def test_heavy_lock_and_type_over_quality(self):
        h = self.h
        heavy = {'id':'9','type':'Plate Armor','quality':2}
        light = {'id':'8','type':'Shade Armor','quality':5}
        self.assertGreater(h._equip_key(13,heavy),h._equip_key(13,light))
        self.assertIsNone(h._pick_gear(13,[dict(heavy,broken=True),light],'9'))
        self.assertEqual(h._pick_gear(13,[heavy,light],'8')['id'], '9')

    @staticmethod
    def bag(potions, slot='900'):
        return ('<table class="itemlist"><tr><td>Health Potion</td><td>%s</td></tr>'
                '<tr><td>Health Draught</td><td>30</td></tr></table>'
                '<div id="item_slots">Battle Slots <div onclick="commit_slot(1)"><div id="item_%s">'
                'Health Potion 12</div></div></div>' % (potions, slot))

    def test_small_potion_topup_counts_only_potions(self):
        h = self.h
        h._bot.req.side_effect = [self.bag(2), self.bag(5)]
        h.buy_item = Mock(return_value=True)
        h._spend_budget = Mock(return_value=150)
        h.fetch_status = Mock(return_value={})
        h.check_items()
        h.buy_item.assert_called_once_with(11195, 3, 're')

    def test_potion_budget_and_invalid_inventory(self):
        for page in (self.bag(3), self.bag(2), '<html>unavailable</html>'):
            h = self.h
            h._bot.req.side_effect = [page]
            h.buy_item = Mock()
            h._spend_budget = Mock(return_value=149 if page == self.bag(2) else 1000)
            h.check_items()
            h.buy_item.assert_not_called()

    def test_potion_slot_one_must_be_verified(self):
        h = self.h
        h._bot.req.side_effect = [self.bag(5),'ok', self.bag(5)]
        self.assertFalse(h.ensure_battle_items())
        h._bot.req.side_effect = [self.bag(5),'ok', self.bag(5, '11195')]
        self.assertTrue(h.ensure_battle_items())
        call = h._bot.req.call_args_list[-2]
        self.assertEqual(dict(call.kwargs['form']), {'slot':'1','item':'11195'})

    def attr_page(self, left):
        return ''.join('<div id="%s">%d</div>' % pair for pair in
                       [('remaining_exp',left),('str_left',6),('end_left',4),('dex_left',2),
                        ('agi_left',2),('wis_left',1),('int_left',1)])

    def test_attribute_priority_rechecked_and_logged(self):
        h = self.h
        h._bot.req.side_effect = [self.attr_page(13), '', self.attr_page(7), '',
                                  self.attr_page(1), '', self.attr_page(0)]
        h.do_attr()
        forms = [c.kwargs['form'] for c in h._bot.req.call_args_list if c.kwargs]
        picks = [next(a for a in h.ATTRS if f[a+'_delta']=='1') for f in forms]
        self.assertEqual(picks,['str','str','wis'])
        self.assertIn('力量 +2', h._logs[-1])
        self.assertIn('智慧 +1', h._logs[-1])

    def test_no_resubmission_when_exp_stays_flat(self):
        h = self.h
        h._bot.req.side_effect = None
        h._bot.req.return_value = self.attr_page(13)
        h.do_attr()
        self.assertEqual(sum(c.kwargs.get('method')=='POST' for c in h._bot.req.call_args_list), 1)
        self.assertNotIn('加点完成', h._logs[-1])

    def test_switch_disables_all_attr_calls(self):
        h = self.h
        h._state['options']['auto_attr'] = False
        h.do_attr()
        h._bot.req.assert_not_called()

    def isolated_run(self, outcomes):
        h = self.h
        h._bot.req.side_effect = None
        h._bot.req.return_value = ''.join('init_battle(%s)' % (i+1) for i in range(len(outcomes)))
        h.fetch_status = Mock(return_value={'stamina':90,'level':41})
        h.auto_equip = Mock(return_value=True)
        h.do_repair = Mock()
        h.do_attr = Mock()
        h.check_items = Mock()
        h.ensure_battle_items = Mock()
        h._ensure_arena_difficulty = Mock()
        h.maybe_raise_difficulty = Mock(return_value=True)
        h.maybe_lower_difficulty = Mock(return_value=True)
        h.enter_battle = Mock(return_value='')
        h._ensure_grind_difficulty = Mock(return_value=5)
        h._minutes_to_dawn = Mock(return_value=600)
        h.sell_junk = Mock()
        todo = iter(outcomes)
        def result(*args):
            outcome = next(todo)
            h._result['defeat'] = outcome == 'loss'
            return '', {'loss':['Defeated'], 'win':['You are Victorious'], 'unknown':[]}[outcome]
        h.fight = Mock(side_effect=result)
        return h

    def test_first_loss_lowers_immediately_once_even_if_mixed(self):
        h = self.isolated_run(['loss','win','loss'])
        at = []
        h.maybe_lower_difficulty.side_effect = lambda: at.append(h.enter_battle.call_count) or True
        h.run_arena()
        self.assertEqual(at,[1])
        self.assertEqual((h.auto_equip.call_count,h.do_attr.call_count),(3,3))
        self.assertEqual((h._cycle['arena_w'],h._cycle['arena_l'],h._cycle['arena_left']), (1,2,0))
        h.maybe_raise_difficulty.assert_not_called()
        h.fight.side_effect = lambda *args: ('',['Defeated'])
        h.run_arena()
        self.assertEqual(at,[1])

    def test_wins_raise_once(self):
        h = self.isolated_run(['win','win'])
        h.run_arena()
        h.maybe_raise_difficulty.assert_called_once_with()
        h.maybe_lower_difficulty.assert_not_called()

    def test_unknown_is_neither_winner_nor_loser(self):
        h = self.isolated_run(['unknown'])
        with self.assertRaises(RuntimeError):
            h.run_arena()
        self.assertEqual(h._cycle['arena_w'],0)
        h.maybe_raise_difficulty.assert_not_called()
        h.maybe_lower_difficulty.assert_not_called()

    def test_every_grind_rechecks_and_prepares(self):
        h = self.isolated_run(['loss','loss'])
        h.fetch_status.side_effect = [{'stamina':77,'level':41},{'stamina':76,'level':42},{'stamina':65}]
        events = []
        h._ensure_grind_difficulty.side_effect = lambda: events.append('max') or 5
        h.enter_battle.side_effect = lambda *a: events.append('enter') or ''
        h.run_grindfest()
        self.assertEqual(events,['max','enter','max','enter'])
        self.assertEqual((h.auto_equip.call_count,h.do_attr.call_count),(2,2))
        self.assertEqual(h._cycle['gf_losses'],2)
        h.maybe_lower_difficulty.assert_not_called()

    def test_skip_at_floor_or_before_dawn(self):
        h = self.isolated_run(['loss'])
        h._totals['arena_day'] = h.time.strftime('%Y-%m-%d', h.time.gmtime())
        h._state['stats']['level'] = 41
        self.assertEqual(h._grind_floor(), h.MIN_STAMINA+h.arena_need(41)[2])
        h._minutes_to_dawn.return_value = 119
        h.run_grindfest()
        h.enter_battle.assert_not_called()
        h._ensure_grind_difficulty.assert_not_called()

    def test_manual_single_no_profit_cleanup_or_difficulty_change(self):
        h = self.isolated_run(['loss','loss'])
        import inspect
        self.assertIn('single', inspect.signature(h.run_cycle).parameters)
        h._totals['arena_day'] = 'before-manual'
        h.CFG['auto_loop'] = True
        h.run_cycle(single=True)
        self.assertEqual(h.fight.call_count,1)
        self.assertEqual(h._cycle['arena_left'],1)
        h.maybe_lower_difficulty.assert_not_called()
        h._ensure_arena_difficulty.assert_not_called()
        h.sell_junk.assert_not_called()
        self.assertNotIn('arena_first_loss_day',h._totals)
        self.assertEqual(h._totals['arena_day'], 'before-manual')

    def test_single_ring_never_falls_through(self):
        h = self.isolated_run(['win'])
        import inspect
        self.assertIn('single', inspect.signature(h._cycle_pass).parameters)
        h.fetch_status.return_value = {'stamina':90,'level':50,'tokens':1}
        h._bot.req.side_effect = lambda path: 'init_battle(8)' if path.endswith('=rb') else ''
        h._cycle_pass(single=True)
        self.assertEqual(h.fight.call_count,1)
        h._ensure_grind_difficulty.assert_not_called()
        h.sell_junk.assert_not_called()

    def test_single_grind_without_arena_still_max(self):
        h = self.isolated_run(['loss'])
        import inspect
        self.assertIn('single', inspect.signature(h._cycle_pass).parameters)
        h._bot.req.return_value = ''
        h._cycle_pass(single=True)
        h._ensure_grind_difficulty.assert_called_once_with()
        self.assertEqual(h.fight.call_count,1)
        h.sell_junk.assert_not_called()

    def test_dawn_holds_ring_and_grind(self):
        h = self.isolated_run([])
        h.fetch_status.return_value = {'stamina':90,'level':50,'tokens':1}
        h._minutes_to_dawn.return_value = 85
        h.do_bloodring = Mock()
        h.run_grindfest = Mock()
        h._cycle_pass()
        h.do_bloodring.assert_not_called()
        h.run_grindfest.assert_not_called()

    def test_stop_skips_selling(self):
        h = self.isolated_run(['loss'])
        h._bot.req.return_value = ''
        def halt(*args, **kwargs):
            h._stop['main'] = True
        h.run_grindfest = Mock(side_effect=halt)
        h._cycle_pass()
        h.sell_junk.assert_not_called()

    def sale_panel(self):
        h = self.h
        h._state.update(worn_ids=['7'],broken_ids=['8'])
        h._state['options'].update(auto_clean=True)
        h._bot.req.side_effect = None
        h._bot.req.return_value = ('<input name="postoken" value="example">'
           '<input name="eqids[]" value="7"><input name="eqids[]" value="8">'
           '<input name="eqids[]" value="9"><input name="eqids[]" value="9">'
           '<input disabled name="eqids[]" value="10">')
        h.fetch_status = Mock(side_effect=[{'credits':500},{'credits':525}])
        return h

    def test_only_broken_if_no_new_permission(self):
        h = self.sale_panel()
        h.sell_junk()
        calls = [c for c in h._bot.req.call_args_list if c.kwargs.get('method')=='POST']
        self.assertEqual(len(calls),1)
        self.assertIn('screen=sell', calls[0].args[0])
        self.assertEqual(calls[0].kwargs['form']['eqids[]'],['8'])

    def test_sell_spares_only_if_opted_in_pay_by_received(self):
        h = self.sale_panel()
        h._state['options']['sell_all_spare'] = True
        h.sell_junk()
        self.assertEqual(h._cycle['cr'], 25)
        self.assertEqual(h._totals['credits'],25)
        self.assertEqual(h._bot.req.call_args.kwargs['form']['eqids[]'],['8','9'])
        h._sync_stats({'credits':525})
        self.assertEqual(h._totals['credits'],25)

    def test_sale_no_guessed_credit(self):
        h = self.sale_panel()
        h._state['options']['sell_all_spare'] = True
        h.fetch_status.side_effect = [{'credits':500},{'credits':500}]
        h.sell_junk()
        self.assertEqual(h._cycle['cr'],0)
        self.assertTrue(any('未确认' in line for line in h._logs))

    def test_cleanup_off_or_no_fresh_equipment_skips_selling(self):
        h = self.sale_panel()
        h._state['options']['auto_clean'] = False
        h.sell_junk()
        h._state['options']['auto_clean'] = True
        h._state.pop('worn_ids',None)
        h.sell_junk()
        h._bot.req.assert_not_called()

    def repair_fixture(self, enough, extra=False):
        h = self.h
        h._state['options'].update(auto_repair=True,repair_buy_extra=extra)
        h.CFG.update(repair_min_q=1)
        h.buy_item = Mock(return_value=True)
        h._spend_budget = Mock(return_value=1500)
        h.fetch_status = Mock(return_value={})
        def req(path, **kwargs):
            if 'equip_slot=' in path:
                slot = path.split('=')[-1]
                label = {'1':'Rapier','2':'Kite Shield','11':'Plate Armor','12':'Leather Armor','13':'Plate Armor'}.get(slot)
                if not label:
                    return ''
                broken = '' if slot=='13' else '❌'
                return ('showequipped_eqid=%s;<tr class="eqtplabel"><td>%s</td></tr>'
                        '<tr><td><input name="eqids[]" value="%s">%s Average %s</td></tr>'
                        % (slot,label,slot,broken,label))
            if kwargs:
                return 'submitted'
            candidates = ['1','2','11','12','13']
            import json
            ids = ''.join('<input name="eqids[]" value="%s">' % k for k in candidates)
            eq = {k:{'t':'Average Test','m':{'60053':1}} for k in candidates}
            stock = 10 if enough or h.buy_item.call_count else 0
            return ('<input name="postoken" value="example">' + ids + 'eqitems=' + json.dumps(eq) +
                    ';itemdata=' + json.dumps({'60053':{'c':stock}}) + ';')
        h._bot.req.side_effect = req
        return h

    def test_repair_off_by_default(self):
        h = self.h
        h.do_repair()
        self.assertFalse(h._state['options']['auto_repair'])
        h._bot.req.assert_not_called()

    def test_repair_broken_hands_and_heavy_only(self):
        h = self.repair_fixture(True)
        h.do_repair()
        h.buy_item.assert_not_called()
        posted = [c.kwargs['form'] for c in h._bot.req.call_args_list if c.kwargs]
        self.assertEqual(len(posted),1)
        self.assertEqual(set(posted[0]['eqids[]']),{'1','2','11'})

    def test_repair_no_material_purchase_without_optin(self):
        h = self.repair_fixture(False)
        h.do_repair()
        h.buy_item.assert_not_called()
        self.assertFalse(any(c.kwargs for c in h._bot.req.call_args_list))

    def test_repair_buy_plus_five_only_when_enabled_and_budgeted(self):
        h = self.repair_fixture(False,True)
        h.do_repair()
        h.buy_item.assert_called_once_with(60053,8)
        h = self.repair_fixture(False,True)
        h._spend_budget.return_value = 0
        h.do_repair()
        h.buy_item.assert_not_called()

    def test_failed_highest_confirmation_prevents_entry(self):
        h = self.isolated_run(['loss'])
        h._ensure_grind_difficulty.side_effect = RuntimeError('could not verify highest')
        with self.assertRaises(RuntimeError):
            h.run_grindfest(single=True)
        h.enter_battle.assert_not_called()
        h.fight.assert_not_called()

    def test_missing_maximum_is_not_normal(self):
        h = self.h
        h._bot.req.side_effect = None
        h._bot.req.return_value = ('<fieldset disabled><input name="difflevel" value="7"></fieldset>'
                                  '<input name="difflevel" value="1" checked>')
        self.assertEqual(h._ensure_grind_difficulty(),1)

    def test_queued_stop_is_not_discarded(self):
        h = self.isolated_run(['loss'])
        h._stop['main'] = True
        h._state['worlds']['main'].update(running=True,status='停止中')
        h.run_cycle(single=True)
        h._bot.ensure.assert_not_called()
        self.assertFalse(h._state['worlds']['main']['running'])
        h.enter_battle.assert_not_called()

    def test_unlock_during_grind_readback(self):
        h = self.h
        h._state['options']['grind_follow_arena'] = False
        old = '<input name="difflevel" value="4" checked><input name="difflevel" value="5">'
        newer = '<input name="difflevel" value="5" checked><input name="difflevel" value="6">'
        h._bot.req.side_effect = [old, old, '', newer]
        with self.assertRaises(RuntimeError):
            h._ensure_grind_difficulty()

    def test_forty_per_call(self):
        h = self.h
        h._bot.req.side_effect = lambda url,**kw: '' if kw else self.attr_page(1000-h._bot.req.call_count)
        h.do_attr()
        self.assertEqual(sum(c.kwargs.get('method')=='POST' for c in h._bot.req.call_args_list),40)


    def test_rotation_with_active_gear_and_65_minimum(self):
        h = self.isolated_run(['win','loss','loss','loss','loss','loss'])
        h.MIN_STAMINA = 65
        h._state['stats']['level'] = 41
        self.assertEqual(h._grind_floor(),67)
        h._bot.req.return_value = 'init_battle(1) init_battle(3) init_battle(5) init_battle(8)'
        h.fetch_status.side_effect = [{'stamina':s, 'level':41, 'tokens':0}
                                      for s in [80,80,79,78,77,76,69,68,67,67]]
        h._cycle_pass()
        h.maybe_lower_difficulty.assert_called_once_with()
        self.assertEqual((h._cycle['arena_w'], h._cycle['arena_l']), (1,3))
        self.assertEqual((h._cycle['gf_runs'],h._ensure_grind_difficulty.call_count), (2,2))
        self.assertEqual(h.do_attr.call_count,7)
        self.assertEqual(h.auto_equip.call_count,7)
        h.sell_junk.assert_called_once_with()

    def test_switch_max_readback_and_persistent_arena(self):
        h = self.h
        h._state['options']['grind_follow_arena'] = False
        old = '<input name="difflevel" value="4" checked><input name="difflevel" value="5">'
        new = '<input name="difflevel" value="4"><input name="difflevel" value="5" checked>'
        h._totals['arena_diff'] = 4
        h._bot.req.side_effect = [old,old,'',new]
        self.assertEqual(h._ensure_grind_difficulty(),5)
        self.assertEqual(h._totals['arena_diff'],4)
        self.assertEqual(h._state['stats']['difficulty'].lower(),'nintendo')

    def test_mode_fails_before_first_sale_if_unconfirmed(self):
        h = self.isolated_run(['win'])
        h._state['options']['sell_all_spare'] = True
        h.auto_equip.return_value = False
        h.fetch_status.return_value = {'level':41,'stamina':h.MIN_STAMINA}
        h._cycle_pass()
        h.sell_junk.assert_not_called()
