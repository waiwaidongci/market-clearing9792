import {feedback} from '../components/common/fields.js';
import {empty, panel, pill} from '../components/common/panels.js';
import {table} from '../components/common/table.js';
import {ARCHIVE} from '../constants/enums.js';
import {handler, poll} from '../hooks/action.js';
import {session} from '../stores/session.js';
import {workspace} from '../stores/workspace.js';
import {button, el, link, p} from '../utils/dom.js';
import {date} from '../utils/format.js';

function actionCell(item, error, refresh) {
  const wrap = el('div', {class:'row-actions'});
  const post = (label, fn) => {
    const control = button(label, {class:'quiet'});
    control.addEventListener('click', handler(control, error, async () => { await fn(); await refresh(); }));
    return control;
  };
  if (item.state === 'pending') {
    wrap.append(session.canWrite
      ? post('整批归档', () => workspace.archive(item.dataset_id))
      : p('等待归档', 'subtle'));
  } else if (item.state === 'archiving') {
    wrap.append(pill(ARCHIVE.archiving, item.state), p(`已归档 ${item.cursor}/${item.row_count} 笔`, 'subtle'));
  } else if (item.state === 'archived') {
    wrap.append(session.canReview
      ? post('重新打开核对', () => workspace.verifyArchive(item.id))
      : p('等待主管逐笔核对', 'subtle'));
  } else if (item.state === 'verified') {
    wrap.append(session.canReview
      ? post('清除在线明细', () => workspace.purgeArchive(item.id))
      : p('等待主管清除在线明细', 'subtle'));
  } else if (item.state === 'purged') {
    wrap.append(pill(ARCHIVE.purged, item.state), link('查看批次', `#inputs/${item.dataset_id}`, {class:'quiet'}));
  } else if (item.state === 'corrupt') {
    wrap.append(pill(ARCHIVE.corrupt, item.state));
    if (item.online_rows > 0) {
      wrap.append(session.canWrite
        ? post('按原批号重建档案', () => workspace.retryArchive(item.id))
        : p('等待重传修复', 'subtle'));
    } else {
      wrap.append(session.canWrite
        ? link('重传相同双账修复', '#inputs', {class:'quiet'})
        : p('请重传原双账修复', 'subtle'));
    }
  }
  return wrap;
}

export async function archivesPage(route, refresh) {
  const {datasets, archives} = workspace;
  const error = feedback();
  const archivable = datasets.filter(item =>
    !archives.some(archive => archive.dataset_id === item.id && archive.state !== 'pending'));
  const selector = el('select', {id:'archive-dataset', name:'dataset_id', required:true},
    archivable.map(item => el('option', {value:item.id}, `${item.name} · ${item.row_count} 行`)));
  const submit = button('整批归档', {type:'submit', class:'primary', 'data-testid':'start-archive'});
  const form = session.canWrite && el('form', {class:'fields',
    onSubmit:handler(submit, error, async event => {
      const data = new FormData(event.target);
      await workspace.archive(Number(data.get('dataset_id')));
      await refresh();
    })}, el('label', {class:'field', for:'archive-dataset'}, el('span',{},'选择数据批次'), selector),
    p('清分仍沿用原批号；归档中断会按游标续跑，不重复归档。', 'subtle'), submit, error);

  const rows = archives.map(item => ({...item,
    dataset: datasets.find(ds => ds.id === item.dataset_id)}));
  const list = table([
    {label:'原批号 / 批次', render: item => item.dataset_name
      ? link(item.dataset_name, `#inputs/${item.dataset_id}`) : `批次 ${item.dataset_id}`},
    {key:'row_count', label:'明细笔数'},
    {key:'online_rows', label:'在线明细'},
    {label:'档案状态', render: item => pill(ARCHIVE[item.state] || item.state, item.state)},
    {label:'更新时间', render: item => date(item.updated_at)},
    {label:'操作', render: item => actionCell(item, error, refresh)},
  ], rows, {caption:'归档记录', empty:'还没有归档记录。选择批次发起整批归档。'});

  const busy = archives.some(item => item.state === 'archiving');
  if (busy) {
    poll(() => workspace.refresh().then(() => workspace.archives),
      items => !items.some(item => item.state === 'archiving'),
      () => location.hash.startsWith('#archives'))
      .then(done => { if (done) refresh(); })
      .catch(() => undefined);
  }

  const rules = el('ul', {class:'method-list'}, [
    '重新打开档案逐笔核对无误后，在线明细才不再保留；清除与清分并发时不会读漏或读重。',
    '档案损坏只暂停该批清分，其他批次照跑；重传相同双账可修好原批，不另建批次。',
    '跨月退扣与冲正仍可从已归档档案回查原核销流水。',
  ].map(text => el('li', {}, text)));

  return el('div', {class:'two-col'},
    el('div', {class:'wide-panel'},
      panel('历史双账归档', form || p('只读角色可查看下方归档状态。', 'empty')),
      panel('归档记录', list),
      archives.some(item => item.state === 'corrupt') &&
        panel('损坏处理', empty('存在损坏档案，该批清分已暂停。请重传相同双账修复原批后继续清分。'))),
    el('aside', {class:'sidebar-panel'}, panel('归档口径', rules)));
}
