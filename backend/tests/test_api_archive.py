"""归档相关接口的端到端测试（FastAPI TestClient + SQLite）。"""

import io
import csv
import json

import pytest
from fastapi.testclient import TestClient

from src.constants.enums import ArchiveState
from src.main import app
from src.models.archive import Archive
from src.services import archives
from src.services.datasets import template
from tests.factories import historical_redeem, next_month_partial
from src.services.datasets import save as save_dataset


@pytest.fixture
def client():
    with TestClient(app) as handle:
        yield handle


def login(client, username, password):
    resp = client.post('/auth/login', json={'username': username, 'password': password})
    assert resp.status_code == 200, resp.text
    return resp.json()['token']


def auth(token):
    return {'Authorization': f'Bearer {token}'}


def upload_demo(client, token, name='接口双账'):
    resp = client.post('/datasets', headers=auth(token),
                       json={'name': name, 'filename': 'demo.csv', 'csv_text': template()})
    assert resp.status_code == 201, resp.text
    return resp.json()


def to_csv(rows):
    from src.domain.spec import SPEC
    fields = [field['key'] for field in SPEC['fields']]
    buffer = io.StringIO(newline='')
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction='ignore')
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def seal_current():
    """驱动 worker 把所有 archiving 任务推进到封档。"""
    while True:
        lease = archives.claim_archive()
        if lease is None:
            break
        archives.advance_archive(lease)


def test_archive_flow_over_http_with_roles(client, db):
    admin = login(client, 'admin', 'admin-pw')
    analyst = login(client, 'analyst', 'analyst-pw')
    viewer = login(client, 'viewer', 'viewer-pw')

    dataset = upload_demo(client, analyst)

    # 只读角色不能发起归档
    denied = client.post('/archives', headers=auth(viewer), json={'dataset_id': dataset['id']})
    assert denied.status_code == 403

    # 分析员发起整批归档
    resp = client.post('/archives', headers=auth(analyst), json={'dataset_id': dataset['id']})
    assert resp.status_code == 202 and resp.json()['state'] == ArchiveState.ARCHIVING
    # 重复请求不另建任务
    again = client.post('/archives', headers=auth(analyst), json={'dataset_id': dataset['id']})
    assert again.status_code == 202 and again.json()['id'] == resp.json()['id']

    seal_current()
    listed = client.get('/archives', headers=auth(analyst)).json()
    assert listed[0]['state'] == ArchiveState.ARCHIVED
    archive_id = listed[0]['id']

    # 在线明细仍在时重传相同双账：幂等，不扰动已封档的档案
    healthy = upload_demo(client, analyst, name=dataset['name'])
    assert healthy['repaired'] is False and healthy['id'] == dataset['id']

    # 分析员不能核对，只有主管能重新打开档案逐笔核对
    forbidden = client.post(f'/archives/{archive_id}/verify', headers=auth(analyst))
    assert forbidden.status_code == 403
    verified = client.post(f'/archives/{archive_id}/verify', headers=auth(admin))
    assert verified.status_code == 200 and verified.json()['state'] == ArchiveState.VERIFIED

    # 核对通过后清除成功，且在线明细清空但批次仍可查
    purged = client.post(f'/archives/{archive_id}/purge', headers=auth(admin))
    assert purged.status_code == 200 and purged.json()['state'] == ArchiveState.PURGED
    detail = client.get(f"/datasets/{dataset['id']}", headers=auth(admin)).json()
    assert detail['rows'] == [] and detail['row_count'] == dataset['row_count']


def test_reupload_repairs_purged_batch_and_clearing_resumes(client, db):
    admin = login(client, 'admin', 'admin-pw')
    analyst = login(client, 'analyst', 'analyst-pw')
    dataset = upload_demo(client, analyst, name='待修复批')
    client.post('/archives', headers=auth(analyst), json={'dataset_id': dataset['id']})
    seal_current()
    archive_id = client.get('/archives', headers=auth(admin)).json()[0]['id']
    client.post(f'/archives/{archive_id}/verify', headers=auth(admin))
    client.post(f'/archives/{archive_id}/purge', headers=auth(admin))

    # 已清除后重传相同双账：原批号修复，不新建批次
    repaired = upload_demo(client, analyst, name='待修复批')
    assert repaired['repaired'] is True and repaired['id'] == dataset['id']
    state = client.get(f'/archives/{archive_id}', headers=auth(admin)).json()
    assert state['state'] == ArchiveState.ARCHIVING

    seal_current()
    sealed = client.get(f'/archives/{archive_id}', headers=auth(admin)).json()
    assert sealed['state'] == ArchiveState.ARCHIVED

    # 损坏批次禁止发起清分；修复封档后恢复正常
    with db() as session:
        job = session.get(Archive, archive_id)
        job.state = ArchiveState.CORRUPT
        session.commit()
    blocked = client.post('/runs', headers=auth(analyst),
                          json={'dataset_id': dataset['id'], 'name': '清分', 'params': {}})
    assert blocked.status_code == 409 and '档案损坏' in blocked.json()['detail']

    with db() as session:
        job = session.get(Archive, archive_id)
        job.state = ArchiveState.ARCHIVED
        session.commit()
    run = client.post('/runs', headers=auth(analyst),
                      json={'dataset_id': dataset['id'], 'name': '清分', 'params': {}})
    assert run.status_code == 202


def test_cross_month_adjustment_upload_resolves_archived_original(client, db):
    analyst = login(client, 'analyst', 'analyst-pw')
    # 先把含 10 月原核销的批次归档并清除在线明细
    with db() as session:
        item, _c, _r = save_dataset(session, '10 月双账', 'oct.csv', historical_redeem(), 'analyst')
        archives.request_archive(session, item.id, 'analyst')
        session.commit()
    seal_current()
    with db() as session:
        job = session.query(Archive).filter_by(dataset_id=item.id).one()
        archives.reopen_and_verify(session, job.id, 'admin')
        archives.purge_online(session, job.id, 'admin')
        session.commit()

    # 只含跨月退扣、不含原核销的文件，因能从档案回查原单而导入成功
    ok = client.post('/datasets', headers=auth(analyst),
                     json={'name': '11 月退扣', 'filename': 'nov.csv', 'csv_text': to_csv(next_month_partial())})
    assert ok.status_code == 201, ok.text

    # 引用无法回查的原单时仍被严格拒绝
    rejected = client.post('/datasets', headers=auth(analyst),
                           json={'name': '无主退扣', 'filename': 'x.csv',
                                 'csv_text': to_csv(next_month_partial(original='NOPE'))})
    assert rejected.status_code == 422 and '须引用同账中的原核销流水' in rejected.json()['detail']
