import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError


def manifest(lines, maximum=45000, **extra):
    return {'lines': [dict(line) for line in lines], 'reefer_payload_kg': maximum, **extra}


class PayloadBatchTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'batches.sqlite3', workflow.configure, workflow.ACTIONS)
        packet = json.loads(Path('fixtures/cargo-circular-41.json').read_text())
        self.record = packet['entries'][0]['id']
        self.app.dispatch('stage-cargo-circular', packet)
        self.app.dispatch('publish-cargo-circular', {'packet': packet['packet'], 'expected_version': 0})
        self.lines = [{'quantity': '１，５ ＭＴ', 'decimal_mark': ','} for _ in range(24)]

    def check(self, data):
        return self.app.dispatch('check-reefer-payload', data)[0]

    def read(self, batch):
        return self.app.dispatch('read-payload-batch', {'batch': batch})[0]

    def correct_circular(self):
        amendment = {'packet': 'corrected-issue', 'source': 'Amendment to North pier circular 41',
                     'entries': [{'id': self.record, 'alias': 'MT', 'dimension': 'weight', 'basis': 'net',
                                  'equipment': ['reefer'], 'factor': '1000', 'maximum': '2000',
                                  'line_kind': 'manifest', 'citation': 'North pier notation circular 41'}]}
        self.app.dispatch('stage-cargo-circular', amendment)
        self.app.dispatch('publish-cargo-circular', {'packet': 'corrected-issue', 'expected_version': 1})

    def block_record(self):
        note = {'incident': 'editorial-hold', 'record': self.record, 'effect': 'block',
                'cause': 'Source discrepancy under review', 'expected_incident_sequence': 0}
        return self.app.dispatch('flag-evidence', note)[0]

    def test_issued_batch_keeps_its_snapshot_when_evidence_arrives(self):
        issued = self.check(manifest(self.lines, batch='north-dock-24'))
        self.assertTrue(issued['created'])
        self.assertEqual((issued['version'], issued['incident_cutoff']), (1, 0))
        self.assertEqual(len(issued['lines']), 24)
        self.assertEqual(issued['exceptions'], [])
        self.assertEqual(issued['loading_status'], 'within_payload')
        self.assertEqual(issued['unadopted'], {'corrections': [], 'incidents': []})

        # A late correction rewrites the circular, then a hard stop targets the record the batch already read.
        self.correct_circular()
        self.block_record()

        replayed = self.check(manifest(self.lines, batch='north-dock-24'))
        self.assertFalse(replayed['created'])
        self.assertEqual(replayed['lines'], issued['lines'])
        self.assertEqual(replayed['exceptions'], [])
        self.assertEqual(replayed['known_net_kg'], issued['known_net_kg'])
        self.assertEqual((replayed['version'], replayed['incident_cutoff']), (1, 0))
        unadopted = replayed['unadopted']
        self.assertEqual(unadopted['corrections'], [{'record': self.record, 'operation': 'updated'}])
        self.assertEqual([(event['record'], event['effect']) for event in unadopted['incidents']],
                         [(self.record, 'block')])

        reread = self.read('north-dock-24')
        self.assertFalse(reread['created'])
        self.assertEqual(reread['lines'], issued['lines'])
        self.assertEqual((reread['version'], reread['incident_cutoff']), (1, 0))
        self.assertEqual(reread['unadopted'], unadopted)

        # The next batch adopts the correction and the hard stop for every line.
        followup = self.check(manifest(self.lines, batch='north-dock-24-recheck'))
        self.assertTrue(followup['created'])
        self.assertEqual((followup['version'], followup['incident_cutoff']), (2, 1))
        self.assertEqual(len(followup['exceptions']), 24)
        self.assertEqual({row['outcome'] for row in followup['exceptions']}, {'evidence_withheld'})
        self.assertEqual(followup['loading_status'], 'weight_incomplete')

    def test_retry_does_not_store_a_second_conclusion(self):
        self.check(manifest(self.lines, batch='north-dock-24'))
        self.correct_circular()
        self.block_record()
        again = self.check(manifest(self.lines, batch='north-dock-24'))
        self.assertFalse(again['created'])
        with self.app.storage.connection() as db:
            count = db.execute('SELECT count(*) FROM payload_batch').fetchone()[0]
        self.assertEqual(count, 1)

    def test_batch_identifier_cannot_be_rebound_to_another_manifest(self):
        self.check(manifest(self.lines, batch='north-dock-24'))
        with self.assertRaises(ServiceError) as caught:
            self.check(manifest(self.lines[:12], batch='north-dock-24'))
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, 'batch_reused')

    def test_reading_an_unknown_batch_reports_missing(self):
        with self.assertRaises(ServiceError) as caught:
            self.read('missing')
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(caught.exception.code, 'batch_unknown')

    def test_unadopted_evidence_is_limited_to_records_the_batch_used(self):
        self.check(manifest(self.lines, batch='north-dock-24'))
        unrelated = {'packet': 'unrelated-issue', 'source': 'Packing list notice',
                     'entries': [{'id': 'pl-mass', 'alias': 'MT', 'dimension': 'weight', 'basis': 'net',
                                  'equipment': ['reefer'], 'factor': '1000', 'maximum': '24000',
                                  'line_kind': 'packing-list', 'citation': 'Another pier circular'}]}
        self.app.dispatch('stage-cargo-circular', unrelated)
        self.app.dispatch('publish-cargo-circular', {'packet': 'unrelated-issue', 'expected_version': 1})
        self.assertEqual(self.read('north-dock-24')['unadopted'], {'corrections': [], 'incidents': []})

    def test_batch_accepts_48_lines_and_rejects_49(self):
        lines = [{'quantity': '１，５ ＭＴ', 'decimal_mark': ','} for _ in range(48)]
        result = self.check(manifest(lines, batch='north-dock-48'))
        self.assertEqual(len(result['lines']), 48)
        with self.assertRaises(ServiceError) as caught:
            self.check(manifest([*lines, lines[0]], batch='north-dock-49'))
        self.assertEqual(caught.exception.status, 422)

    def test_check_without_batch_stays_ephemeral(self):
        lines = [{'quantity': '１，５ ＭＴ', 'decimal_mark': ','} for _ in range(48)]
        result = self.check(manifest(lines))
        self.assertNotIn('batch', result)
        self.assertEqual(len(result['lines']), 48)
        with self.app.storage.connection() as db:
            count = db.execute('SELECT count(*) FROM payload_batch').fetchone()[0]
        self.assertEqual(count, 0)

    def test_48_line_batch_completes_within_two_seconds(self):
        lines = [{'quantity': '１，５ ＭＴ', 'decimal_mark': ','} for _ in range(48)]
        started = time.perf_counter()
        result = self.check(manifest(lines, batch='north-dock-48'))
        elapsed = time.perf_counter() - started
        self.assertEqual(len(result['lines']), 48)
        self.assertLess(elapsed, 2.0)
