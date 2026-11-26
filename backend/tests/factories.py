"""构造演示双账与跨月数据的测试辅助。"""

from src.domain.demo import demo_rows
from src.domain.spec import CAMPUS, CANTEEN, PARTIAL, REDEEM, REVERSE
from src.models.source import Dataset
from src.services.datasets import checksum, save


def make_dataset(db, name='11 月双账', rows=None, actor='analyst'):
    rows = demo_rows() if rows is None else rows
    item, _created, _repaired = save(db, name, 'demo.csv', rows, actor)
    db.commit()
    return item


def row(ledger, key, day, zone, group, kind, cents, original=None):
    return {'ledger': ledger, 'transaction_key': key, 'posting_date': day, 'zone': zone,
            'merchant_group': group, 'kind': kind, 'original_key': original, 'amount_cents': cents}


def historical_redeem(day='2026-10-15', key='C900'):
    """10 月已归档的原核销（跨月退扣场景）。"""
    return [
        row(CAMPUS, key, day, '东校区', '自营档口', REDEEM, 1000),
        row(CANTEEN, key, day, '东校区', '自营档口', REDEEM, 1000),
    ]


def next_month_partial(key='P900', original='C900', day='2026-11-05', cents=300):
    """11 月批次中的跨月部分退扣，引用 10 月批次原核销。"""
    return [
        row(CAMPUS, key, day, '东校区', '自营档口', PARTIAL, cents, original),
        row(CANTEEN, key, day, '东校区', '自营档口', PARTIAL, cents, original),
    ]
