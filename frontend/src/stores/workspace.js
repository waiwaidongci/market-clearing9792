import {request, saveFile} from '../api/http.js';
import {session} from './session.js';

const call = (path, body) => request(path, {token:session.token, body});
export const workspace = {
  spec: null,
  datasets: [],
  runs: [],
  archives: [],
  async init() { this.spec = await request('/spec'); },
  async refresh() {
    [this.datasets, this.runs, this.archives] =
      await Promise.all([call('/datasets'), call('/runs'), call('/archives')]);
  },
  getDataset: (id, offset = 0) => call(`/datasets/${id}?offset=${offset}`),
  getRun: id => call(`/runs/${id}`),
  getArchive: id => call(`/archives/${id}`),
  upload: data => call('/datasets', data),
  start: data => call('/runs', data),
  review: (id, data) => call(`/runs/${id}/review`, data),
  archive: dataset_id => call('/archives', {dataset_id}),
  verifyArchive: id => call(`/archives/${id}/verify`, {}),
  purgeArchive: id => call(`/archives/${id}/purge`, {}),
  retryArchive: id => call(`/archives/${id}/retry`, {}),
  audit: () => call('/audit'),
  schedules: () => call('/schedules'),
  deliveries: () => call('/deliveries'),
  schedule: data => call('/schedules', data),
  disable: id => call(`/schedules/${id}/disable`, {}),
  download: (path, filename) => saveFile(path, session.token, filename),
};
