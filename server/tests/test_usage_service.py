"""PostgreSQL bind-type contract for the Django-owned billing tables."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from sqlalchemy import select
from sqlalchemy.dialects.postgresql.asyncpg import dialect

from models.subscription import Subscription, UsageTracker
from services.usage_service import UsageService


class UsageTrackerTimezoneTests(unittest.IsolatedAsyncioTestCase):
    async def test_current_period_query_binds_aware_datetimes_as_timestamptz(self):
        offset = timezone(timedelta(hours=5))
        start = datetime(2026, 12, 1, 0, 0, tzinfo=offset)
        end = start + timedelta(days=30)
        subscription = Subscription(id=12, business_id='business', status='active',
            current_period_start=start, current_period_end=end)
        tracker = UsageTracker(id=34, subscription_id=12, period_start=start, period_end=end)
        db = SimpleNamespace(execute=AsyncMock(side_effect=[
            Mock(scalar_one_or_none=Mock(return_value=subscription)),
            Mock(scalar_one_or_none=Mock(return_value=tracker)),
        ]))
        with patch('services.usage_service.billing_business_id', AsyncMock(return_value='business')), \
                patch('services.usage_service.subscription_covers_workspace', AsyncMock(return_value=True)):
            actual = await UsageService.get_active_usage_tracker(db, 'business')
        self.assertEqual(actual, (subscription, tracker))
        compiled = db.execute.call_args_list[1].args[0].compile(dialect=dialect())
        self.assertEqual(str(compiled).count('TIMESTAMP WITH TIME ZONE'), 2)
        self.assertNotIn('TIMESTAMP WITHOUT TIME ZONE', str(compiled))
        self.assertIn(start, compiled.params.values())
        self.assertIn(end, compiled.params.values())
        self.assertIs(subscription.current_period_start.tzinfo, offset)

    async def test_no_active_subscription_does_not_query_usage(self):
        db = SimpleNamespace(execute=AsyncMock(return_value=Mock(scalar_one_or_none=Mock(return_value=None))))
        with patch('services.usage_service.billing_business_id', AsyncMock(return_value='business')):
            self.assertEqual(await UsageService.get_active_usage_tracker(db, 'business'), (None, None))
        db.execute.assert_awaited_once()

    async def test_uncovered_workspace_does_not_read_parent_usage(self):
        subscription = Subscription(id=12, business_id='parent', status='active')
        db = SimpleNamespace(execute=AsyncMock(return_value=Mock(scalar_one_or_none=Mock(return_value=subscription))))
        with patch('services.usage_service.billing_business_id', AsyncMock(return_value='parent')), \
                patch('services.usage_service.subscription_covers_workspace', AsyncMock(return_value=False)):
            self.assertEqual(await UsageService.get_active_usage_tracker(db, 'workspace'), (None, None))
        db.execute.assert_awaited_once()


class BillingTimestampSchemaTests(unittest.TestCase):
    def test_all_billing_timestamp_binds_match_django_timestamptz_columns(self):
        aware = datetime(2026, 12, 2, tzinfo=timezone.utc)
        fields = ((Subscription, 'current_period_start'), (Subscription, 'current_period_end'),
                  (Subscription, 'trial_end'), (Subscription, 'ended_at'),
                  (UsageTracker, 'period_start'), (UsageTracker, 'period_end'))
        for model, name in fields:
            with self.subTest(table=model.__tablename__, column=name):
                statement = select(model.id).where(getattr(model, name) == aware)
                compiled = statement.compile(dialect=dialect())
                self.assertIn('TIMESTAMP WITH TIME ZONE', str(compiled))
                self.assertNotIn('TIMESTAMP WITHOUT TIME ZONE', str(compiled))


if __name__ == '__main__':
    unittest.main()
