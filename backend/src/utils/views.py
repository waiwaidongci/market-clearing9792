from src.utils.time import iso


def dataset(item):
    return {'id': item.id, 'name': item.name, 'filename': item.filename, 'row_count': item.row_count,
            'checksum': item.checksum, 'author': item.author, 'created_at': iso(item.created_at)}


def run(item, detail=False):
    item_view = {'id': item.id, 'dataset_id': item.dataset_id, 'name': item.name, 'status': item.status,
                 'author': item.author, 'review': item.review, 'decision': item.decision,
                 'created_at': iso(item.created_at), 'finished_at': iso(item.finished_at),
                 'scheduled_at': iso(item.scheduled_at), 'schedule_id': item.schedule_id,
                 'has_export': bool(item.export_file), 'error': item.error}
    if detail:
        item_view.update(params=item.params, result=item.result, review_note=item.review_note)
    return item_view


def schedule(item):
    from src.domain.spec import SPEC
    return {'id': item.id, 'name': item.name, 'dataset_id': item.dataset_id, 'recipient': item.recipient,
            'next_at': iso(item.next_at), 'repeat_daily': item.repeat_daily, 'enabled': item.enabled,
            'next_report_day': item.params.get(SPEC['schedule_date_param']) if item.enabled else None}


def delivery(item):
    return {'id': item.id, 'run_id': item.run_id, 'recipient': item.recipient,
            'state': item.state, 'detail': item.detail, 'created_at': iso(item.created_at)}


def archive(item, dataset=None, detail=False):
    view = {
        'id': item.id, 'dataset_id': item.dataset_id, 'state': item.state,
        'archive_file': item.archive_file, 'cursor': item.cursor, 'row_count': item.row_count,
        'checksum': item.checksum, 'error': item.error, 'attempt': item.attempt,
        'author': item.author, 'created_at': iso(item.created_at), 'updated_at': iso(item.updated_at),
        'archived_at': iso(item.archived_at), 'verified_at': iso(item.verified_at),
        'purged_at': iso(item.purged_at),
        'dataset_name': dataset.name if dataset else None,
        'online_rows': len(dataset.rows) if dataset else 0,
    }
    if detail:
        view['verification'] = item.verification
    return view
