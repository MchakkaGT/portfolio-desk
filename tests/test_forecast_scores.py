from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from robinhood_review.paper_decisions import DecisionJournal


class ForecastScoreTests(unittest.TestCase):
    def test_rejected_forecast_is_scored_after_restart_with_proper_probability_and_range_scores(self):
        with tempfile.TemporaryDirectory() as folder:
            now=datetime(2026,11,23,15,30,tzinfo=timezone.utc)
            path=Path(folder)/'journal.sqlite3'
            journal=DecisionJournal(path,clock=lambda:now)
            forecast={'direction':'up','expected_return_pct':2,'confidence':.6,'probability_up':.6,
                      'expected_return_range_pct':{'low':-3,'high':5,'coverage':.8},
                      'probability_basis':'Coarse subjective estimate using the supplied historical distribution.',
                      'uncertainty':'Sparse comparable cases; event outcomes are unknown.',
                      'evidence_basis':['Contemporaneous positive momentum and negative margin evidence.']}
            record=journal.record('job','analyst:XYZ',ticker='XYZ',source='market',stage='analyst',disposition='rejected',
                policy='market-and-earnings-v3',model='gpt-6.1-sol',reasons=[{'code':'risk','message':'Pass despite positive mean.'}],
                forecast=forecast,reference_price=100,reference_as_of=now.isoformat(),horizon_at=(now+timedelta(days=1)).isoformat())
            now+=timedelta(days=1)
            restarted=DecisionJournal(path,clock=lambda:now)
            outcome=restarted.observe(record['id'],'forecast',start=None,end={'price':110,'as_of':now.isoformat()})
            self.assertAlmostEqual(outcome['up_probability_brier'],.16)
            self.assertFalse(outcome['return_interval_covered'])
            self.assertAlmostEqual(outcome['return_interval_score_pp'],58)
            self.assertTrue(outcome['direction_correct'])
            metrics=restarted.summary()['metrics']
            self.assertEqual(metrics['up_probability_sample_size'],1)
            self.assertEqual(metrics['return_interval_coverage'],0)
            self.assertEqual(restarted.for_job('job')[0]['disposition'],'rejected')
            self.assertEqual(len(restarted.evaluation_records()),1)

    def test_inconsistent_probabilities_or_incomplete_enriched_forecasts_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            now=datetime(2026,11,23,15,30,tzinfo=timezone.utc)
            journal=DecisionJournal(Path(folder)/'journal.sqlite3',clock=lambda:now)
            terms=dict(ticker='XYZ',source='market',stage='analyst',disposition='pass',policy='test',
                reasons=[{'code':'risk','message':'Test'}],reference_price=100,reference_as_of=now.isoformat(),
                horizon_at=(now+timedelta(days=1)).isoformat())
            with self.assertRaisesRegex(ValueError,'quantitative forecast'):
                journal.record('j','x',forecast={'direction':'up','probability_up':.7},**terms)
            self.assertEqual(journal.summary()['decision_count'],0)
