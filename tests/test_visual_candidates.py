"""Artifact leads remain bounded and traceable to the original local evidence."""
import unittest

import process as p


class VisualCandidateTests(unittest.TestCase):
    def test_candidates_keep_cross_channel_provenance(self):
        caption = 'Documentation: https://docs.example.org/guide?utm_source=test and example.net.'
        transcript = {'text': 'See Alpha/Relay', 'segments': [{'start': 1.25, 'end': 3, 'text': 'See Alpha/Relay'}]}
        frames = [{'seconds': 5.75, 'lines': [{'text': 'https://github.com/Alpha/Relay'}]}]
        candidates = p.visual_candidates(caption, transcript, frames)
        by_key = {(item['kind'], item['value']): item['evidence'] for item in candidates}
        self.assertEqual(by_key['url', 'https://docs.example.org/guide'], [{'source': 'caption'}])
        self.assertEqual(by_key['domain', 'example.net'], [{'source': 'caption'}])
        repo = by_key['github_repo', 'alpha/relay']
        self.assertIn({'source': 'transcript', 'seconds': 1.25}, repo)
        self.assertIn({'source': 'ocr', 'seconds': 5.75, 'line': 1}, repo)

    def test_unsegmented_transcript_has_no_invented_timestamp(self):
        candidates = p.visual_candidates('', {'text': 'Also see acme/widget', 'segments': []}, [])
        repo, = (c for c in candidates if c['kind'] == 'github_repo')
        self.assertEqual(repo['evidence'], [{'source': 'transcript'}])

    def test_noise_and_private_urls_do_not_surface(self):
        caption = ('Use https://reader:placeholder@example.org/private or '
                   'https://localhost/file and /Users/test/private/file. Try 0.75 mg. '
                   'The raw evidence remains available.')
        self.assertEqual(p.visual_candidates(caption, {}, []), [])

    def test_large_caption_cannot_crowd_out_transcript_or_ocr(self):
        caption = ' '.join(f'https://example.org/guide-{i}' for i in range(150))
        frames = [{'seconds': i, 'lines': [{'text': 'acme/widget'}]} for i in range(24)]
        candidates = p.visual_candidates(caption, {'text':'acme/audio'}, frames)
        by_key = {(c['kind'], c['value']): c['evidence'] for c in candidates}
        self.assertIn(('github_repo', 'acme/audio'), by_key)
        self.assertIn(('github_repo', 'acme/widget'), by_key)
        self.assertLessEqual(len(candidates), 48)
        self.assertLessEqual(len(by_key['github_repo', 'acme/widget']), 4)

    def test_single_frame_lead_is_marked_seen_once(self):
        frames = [{'seconds': 1, 'lines': [{'text': 'acme/once'}, {'text': 'acme/twice'}]},
                  {'seconds': 2, 'lines': [{'text': 'acme/twice acme/spoken acme/written'}]}]
        leads = {c['value']: c for c in p.visual_candidates('acme/written', {'text': 'acme/spoken'}, frames)}
        self.assertIs(leads['acme/once']['seen_once'], True)
        for value in ('acme/twice', 'acme/spoken', 'acme/written'):
            self.assertNotIn('seen_once', leads[value])

    def test_presence_past_the_channel_cap_still_counts(self):
        caption = ' '.join(f'acme/tool-{i}' for i in range(20))
        frames = [{'seconds': 0, 'lines': [{'text': ' '.join(f'acme/other-{i}' for i in range(20))}]},
                  {'seconds': 1, 'lines': [{'text': 'acme/other-0'}]},
                  {'seconds': 2, 'lines': [{'text': 'acme/tool-19'}]}]
        leads = {c['value']: c for c in p.visual_candidates(caption, {}, frames)}
        self.assertNotIn('seen_once', leads['acme/other-0'])
        frames[0]['lines'][0]['text'] = 'acme/tool-19'
        leads = {c['value']: c for c in p.visual_candidates(caption, {}, frames[:1])}
        self.assertNotIn('seen_once', leads['acme/tool-19'])

    def test_one_slide_of_a_carousel_is_not_marked(self):
        lead, = p.visual_candidates('', {}, [{'slide': 2, 'lines': [{'text': 'acme/widget'}]}])
        self.assertNotIn('seen_once', lead)
