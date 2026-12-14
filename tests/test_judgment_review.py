import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from robinhood_review.judgment_review import review


class JudgmentReviewTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        with closing(sqlite3.connect(self.root / 'forward-experiments.sqlite3')) as db, db:
            db.execute('CREATE TABLE cases(captured_at TEXT,data TEXT)')
        with closing(sqlite3.connect(self.root / 'paper-decisions.sqlite3')) as db, db:
            db.execute('CREATE TABLE decisions(id INTEGER,job_id TEXT,ticker TEXT,recorded_at TEXT,stage TEXT,disposition TEXT,data TEXT)')
        with closing(sqlite3.connect(self.root / 'intraday.sqlite3')) as db, db:
            db.execute('CREATE TABLE intraday_bars(ticker TEXT,start_at TEXT,completed_at TEXT,observed_at TEXT,market_session TEXT,open TEXT,close TEXT)')

    def case(self, identity=1, captured='2026-11-23T15:30:00Z', decided='2026-11-23T15:33:00Z'):
        packet = {'source_job_id': str(identity), 'ticker': 'XYZ', 'captured_at': captured,
                  'input': {'forecast_horizon': '2026-11-27T15:30:00Z',
                            'forecast_reference': {'price': '121', 'as_of': captured},
                            'previous_session_reference': {'price': '100'},
                            'trade_kind': 'market', 'allowed_strategies': ['shares','pass'],
                            'technicals': {'signals': {'a':'bullish','b':'bearish'}},
                            'investment_evidence': {'baseline': {'weighted_gross_move_pct': 2}}}}
        with closing(sqlite3.connect(self.root / 'forward-experiments.sqlite3')) as db, db:
            db.execute('INSERT INTO cases VALUES(?,?)',(captured,json.dumps(packet)))
        data={'forecast':None,'evidence':{'strategy':'pass'},'reasons':[{'code':'weak_signal'}]}
        with closing(sqlite3.connect(self.root / 'paper-decisions.sqlite3')) as db, db:
            db.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?,?)',(identity,str(identity),'XYZ',decided,'analyst','rejected',json.dumps(data)))

    def bar(self, start, end, price, *, observed=None, close=None):
        with closing(sqlite3.connect(self.root / 'intraday.sqlite3')) as db, db:
            db.execute('INSERT INTO intraday_bars VALUES(?,?,?,?,?,?,?)',('XYZ',start,end,observed or end,'regular',str(price),str(close or price)))

    def audit(self, as_of='2026-11-23T21:00:00Z'):
        return review(self.root,since='2026-11-20T05:00:00Z',until='2026-11-23T20:00:00Z',as_of=as_of)

    def test_opening_gap_is_not_an_entry_and_missing_original_prediction_stays_unknown(self):
        self.case()
        self.bar('2026-11-23T14:30:00.000000+00:00','2026-11-23T14:35:00Z',120)
        self.bar('2026-11-23T15:30:00.000000+00:00','2026-11-23T15:35:00Z',119)
        self.bar('2026-11-23T15:35:00.000000+00:00','2026-11-23T15:40:00Z',121)
        self.bar('2026-11-23T20:50:00.000000+00:00','2026-11-23T20:55:00Z',122)
        report=self.audit(); row=report['records'][0]
        self.assertAlmostEqual(row['opening_gap_pct'],20)
        self.assertEqual(row['entry_proxy']['open'],121)
        self.assertAlmostEqual(row['indicative_gross_return_pct'],(122/121-1)*100)
        self.assertIsNone(row['original_forecast'])
        self.assertEqual(row['outcome_status'],'partial_mark')
        self.assertEqual(report['shadow_comparisons']['10']['coverage']['known_outcomes'],0)
        self.assertEqual(report['forecast_accuracy']['retrospective_forecasts_created'],0)

    def test_late_observed_prices_cannot_enter_cutoff_report(self):
        self.case()
        self.bar('2026-11-23T15:35:00.000000+00:00','2026-11-23T15:40:00Z',121)
        self.bar('2026-11-23T20:50:00.000000+00:00','2026-11-23T20:55:00Z',999,observed='2026-11-24T01:00:00Z')
        row=self.audit()['records'][0]
        self.assertEqual(row['mark']['price'],121)

    def test_future_packet_is_never_attached_to_earlier_decision(self):
        self.case(captured='2026-11-23T15:34:00Z')
        row=self.audit()['records'][0]
        self.assertEqual(row['feature_status'],'unavailable')
        self.assertNotIn('shadow',row)

    def test_missing_database_is_not_created(self):
        (self.root/'intraday.sqlite3').unlink()
        with self.assertRaises(sqlite3.OperationalError): self.audit()
        self.assertFalse((self.root/'intraday.sqlite3').exists())

    def test_explicit_job_filter_excludes_diagnostics_and_cash_sensitivity_is_labeled(self):
        self.case(identity=1)
        self.case(identity=2)
        report = review(self.root, since='2026-11-20T05:00:00Z', until='2026-11-23T20:00:00Z',
                        as_of='2026-11-23T21:00:00Z', allowed_job_ids={'1'}, allocation_cash_pct=10)
        self.assertEqual([row['job_id'] for row in report['records']], ['1'])
        self.assertEqual(report['counts']['assessments'], 1)
        self.assertEqual(report['specification']['risk']['allocation_cash_pct'], 10)
        self.assertIn('hypothetical', report['specification']['risk']['basis'])
        for comparison in report['shadow_comparisons'].values():
            self.assertEqual(comparison['execution']['allocation_cash_pct'], 10)
            self.assertNotIn('max_debit', comparison['execution'])
