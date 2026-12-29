"""What the owner started and has not finished: trial dates and the open list. All data is synthetic."""
from datetime import timedelta
import json
import unittest

import process as p
from test_decisions import NOW, OTHER, SID
import test_ledger
from test_ledger import REPO, said, tool
from test_trials import RIVAL, TRIAL_ID, closing, opening

SOLO = [REPO]


class Vault(unittest.TestCase):
    setUp = test_ledger.LedgerTests.setUp
    path = test_ledger.LedgerTests.path
    sha = test_ledger.LedgerTests.sha
    note = test_ledger.LedgerTests.note
    publish = test_ledger.LedgerTests.publish
    decide = test_ledger.LedgerTests.decide
    rows = test_ledger.LedgerTests.rows
    snapshot = test_ledger.LedgerTests.snapshot
    config = test_ledger.LedgerTests.config
    run_main = test_ledger.LedgerTests.run_main

    def refused(self, payload, pattern, now=NOW):
        before = self.snapshot()
        with self.assertRaisesRegex(p.InputError, pattern):
            self.decide(payload, now=now)
        self.assertEqual(self.snapshot(), before)

    def items(self, now=NOW):
        return p.open_items(p.read_notes(self.notes), p.read_ledger(self.ledger_path), now)

    def reasons(self, now=NOW):
        return [(row['name'], row['reason'], row['days']) for row in self.items(now)]


class TrialRuleTests(Vault):
    def test_a_new_trial_needs_a_next_step_and_a_near_date(self):
        self.decide({'items': [tool(source_id=None)]})
        for field in ('next_step', 'due_on'):
            trial = opening(SOLO)
            del trial[field]
            self.refused({'trials': [trial]}, field)
        for due in ('2026-01-04', '2026-01-20', 'Friday'):
            self.refused({'trials': [opening(SOLO, due_on=due)]}, 'date')
        self.refused({'trials': [opening(SOLO, next_step='two\nlines')]}, 'next_step')
        for due, question in (('2026-01-05', 'Today?'), ('2026-01-19', 'In two weeks?')):
            self.decide({'trials': [opening(SOLO, due_on=due, question=question)]})

    def test_only_two_trials_are_open_at_once(self):
        self.decide({'items': [tool(source_id=None)],
                     'trials': [opening(SOLO), opening(SOLO, question='Second?')]})
        third = opening(SOLO, question='Third?')
        self.refused({'trials': [third]}, 'Second')
        self.decide({'trials': [closing(TRIAL_ID), third]})

    def test_a_rerun_after_the_due_date_is_harmless(self):
        payload = {'items': [tool(source_id=None)], 'trials': [opening(SOLO), opening(SOLO, question='Second?')]}
        self.decide(payload)
        before = self.snapshot()
        self.decide(payload, now=NOW + timedelta(days=30))
        self.assertEqual(self.snapshot(), before)

    def test_a_trial_stored_before_dates_existed_can_be_listed_and_closed(self):
        self.decide({'items': [tool(source_id=None)], 'trials': [opening(SOLO)]})
        ledger = json.loads(self.ledger_path.read_text())
        for field in ('next_step', 'due_on'):
            del ledger['trials'][TRIAL_ID][field]
        self.ledger_path.write_text(json.dumps(ledger))
        listed, = p.open_trials(p.read_ledger(self.ledger_path), NOW)
        self.assertEqual((listed['due_on'], listed['overdue']), (None, False))
        self.decide({'trials': [closing(TRIAL_ID)]})

    def test_open_trials_show_when_they_are_overdue(self):
        self.decide({'items': [tool(source_id=None)], 'trials': [opening(SOLO, due_on='2026-01-08')]})
        ledger = p.read_ledger(self.ledger_path)
        self.assertEqual([p.open_trials(ledger, NOW + timedelta(days=d))[0]['overdue'] for d in (3, 4)], [False, True])

    def test_choosing_trial_needs_a_trial(self):
        self.publish(tool())
        choice = {'source_id': SID, 'expected_sha256': self.sha(), **said('trial')}
        self.refused({'items': [tool(decision=said('trial'))]}, 'Acme Tool.*open a trial')
        self.refused({'decisions': [choice]}, f'{SID}.*open a trial')
        self.refused({'decisions': [choice], 'items': [tool('Rival', RIVAL, source_id=OTHER)],
                      'trials': [opening([RIVAL])]}, SID)
        self.decide({'decisions': [choice], 'items': [tool(decision=said('trial'))], 'trials': [opening(SOLO)]})
        self.assertEqual(self.rows()[REPO]['decision']['choice'], 'trial')

    def test_a_new_note_cannot_choose_trial_without_one(self):
        with self.assertRaisesRegex(p.InputError, 'open a trial'):
            self.publish(notes=[self.note(decision=said('trial'))])
        self.assertEqual(self.snapshot(), {})
        p.publish_bundle({'notes': [self.note(decision=said('trial'))], 'items': [tool()], 'trials': [opening(SOLO)]},
                         self.vault, self.cache, NOW)
        meta = p.read_note(self.path())['metadata']
        self.assertEqual((meta['decision']['choice'], meta['review'], meta['reference_only'], meta['acted_on']),
                         ('trial', 'keep', False, None))

    def test_an_earlier_trial_choice_does_not_block_other_changes(self):
        self.old_choice()
        self.decide({'items': [tool(decision=said('trial'), finding='New finding.')]})
        self.decide({'items': [tool('Rival', RIVAL)]})

    def old_choice(self):
        """A ledger from before the rule: a tool marked trial that nobody opened a trial for."""
        self.publish(tool())
        ledger = json.loads(self.ledger_path.read_text())
        ledger['items'][REPO]['decision'] = {**said('trial'), 'decided_on': '2026-01-05'}
        self.ledger_path.write_text(json.dumps(ledger))


class OpenListTests(Vault):
    old_choice = TrialRuleTests.old_choice

    def test_later_and_untried_choices_are_listed_with_their_age(self):
        self.old_choice()
        self.decide({'items': [tool('Rival', RIVAL, source_id=None, decision=said('later'))]})
        row = next(row for row in self.items(NOW + timedelta(days=9)) if row.get('key') == REPO)
        self.assertEqual((row['reason'], row['days'], bool(row['saved_at'])), ('trial-not-opened', 9, True))
        # A row that came from no post has no saved date, and goes last.
        self.assertEqual((self.items()[-1]['name'], self.items()[-1]['saved_at']), ('Rival', None))
        self.assertNotIn('my private words', json.dumps(self.items()))

    def test_an_open_trial_is_not_listed_twice_and_an_ended_one_asks_for_a_decision(self):
        self.publish(tool(), notes=[self.note()])
        choice = {'source_id': SID, 'expected_sha256': self.sha(), **said('trial')}
        self.decide({'decisions': [choice], 'items': [tool(decision=said('trial'))], 'trials': [opening(SOLO)]})
        self.assertEqual(self.reasons(), [])
        self.decide({'trials': [closing(TRIAL_ID)]})
        self.assertEqual(self.reasons(), [('Acme Tool', 'trial-ended', 0)])
        self.decide({'items': [tool(decision=said('decline'))]})
        self.assertEqual(self.reasons(), [])  # The note still says trial, but its only tool is settled.
        self.decide({'items': [tool(decision=said('adopt'))],
                     'decisions': [{'source_id': SID, 'expected_sha256': self.sha(), **said('adopt', used_on='2026-01-05')}]})
        self.assertEqual(self.reasons(), [])

    def choose(self, choice, sid=SID, **fields):
        return {'source_id': sid, 'expected_sha256': self.sha(sid), **said(choice, **fields)}

    def test_a_note_follows_the_trial_of_its_undecided_tool(self):
        self.publish(tool(), notes=[self.note()])
        self.decide({'decisions': [self.choose('trial')], 'trials': [opening(SOLO)]})
        self.assertEqual(self.items(), [])
        self.decide({'trials': [closing(TRIAL_ID)]})
        self.assertEqual([r['reason'] for r in self.items()], ['trial-ended'])

    def test_a_trial_counts_for_a_choice_made_while_it_was_open(self):
        self.publish(tool(), notes=[self.note()])
        self.decide({'trials': [opening(SOLO)]})
        self.decide({'items': [tool(decision=said('trial'))]}, now=NOW + timedelta(days=1))
        self.decide({'trials': [closing(TRIAL_ID)]}, now=NOW + timedelta(days=3))
        self.assertIn('trial-ended', [r['reason'] for r in self.items(NOW + timedelta(days=3))])

    def test_something_already_tried_needs_no_trial(self):
        self.decide({'items': [tool(source_id=None, decision=said('trial', used_on='2026-01-04'))]})
        self.assertEqual([r['reason'] for r in self.items()], ['trial-ended'])

    def test_dropping_the_only_tool_of_a_later_note_settles_it(self):
        self.publish(tool(decision=said('later')), notes=[self.note(decision=said('later'))])
        self.assertEqual([r['name'] for r in self.items()], ['Acme Tool'])
        self.decide({'items': [tool(decision=said('decline'))]})
        self.assertEqual(self.items(), [])

    def test_a_kept_note_whose_adopted_tool_was_used_is_settled(self):
        self.publish(tool(decision=said('adopt', used_on='2026-01-05')), notes=[self.note(decision=said('adopt'))])
        self.assertEqual(self.items(), [])

    def test_notes_are_listed_until_decided_and_used(self):
        self.publish(notes=[self.note()])
        self.assertEqual([(r['source_id'], r['reason']) for r in self.items()], [(SID, 'undecided')])
        for choice, extra, expected in (('later', {}, ['later']), ('adopt', {}, ['kept-unused']),
                                        ('reference', {}, []), ('decline', {}, []),
                                        ('adopt', {'used_on': '2026-01-05'}, [])):
            self.decide({'decisions': [{'source_id': SID, 'expected_sha256': self.sha(), **said(choice, **extra)}]})
            self.assertEqual([r['reason'] for r in self.items()], expected, msg=choice)

    def test_a_list_post_with_every_tool_decided_is_settled(self):
        self.publish(tool(decision=said('decline')), tool('Rival', RIVAL), notes=[self.note()])
        self.assertEqual([r['reason'] for r in self.items()], ['undecided'])
        self.decide({'items': [tool('Rival', RIVAL, decision=said('decline'))]})
        self.assertEqual(self.items(), [])

    def test_open_command_reads_only(self):
        self.old_choice()
        before = self.snapshot()
        code, out, err = self.run_main('--open')
        data = json.loads(out)
        self.assertEqual((code, err, data['mode'], data['open_trials']), (0, '', 'open', []))
        self.assertIn('trial-not-opened', [row['reason'] for row in data['open_items']])
        self.assertNotIn('my private words', out)
        self.assertEqual(self.snapshot(), before)


if __name__ == '__main__':
    unittest.main()
