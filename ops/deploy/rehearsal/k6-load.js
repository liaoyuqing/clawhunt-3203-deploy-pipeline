// AC1 持续压测：两节点滚动发布期间对 5 个只读接口持续施加读流量。
// 任何 5xx 都会让 http_5xx 计数器大于 0，并让阈值失败（k6 退出码 99）。
import http from 'k6/http';
import { check } from 'k6';
import { Counter } from 'k6/metrics';

const BASE = __ENV.BASE_URL || 'http://127.0.0.1:18080';
const PATHS = [
  '/api/v1/meta',
  '/api/v1/members',
  '/api/v1/spaces',
  '/api/v1/resources',
  '/api/v1/knowledge',
];

export const http_5xx = new Counter('http_5xx');
export const http_4xx = new Counter('http_4xx');

export const options = {
  scenarios: {
    rolling: {
      executor: 'constant-vus',
      vus: Number(__ENV.VUS || 6),
      duration: __ENV.DURATION || '5m',
      gracefulStop: '5s',
    },
  },
  thresholds: {
    http_req_failed: ['rate==0'],
    http_5xx: ['count==0'],
  },
  summaryTrendStats: ['avg', 'p(95)', 'p(99)', 'max'],
};

export default function () {
  const path = PATHS[(__VU + __ITER) % PATHS.length];
  const res = http.get(BASE + path, { tags: { name: path } });
  if (res.status >= 500) http_5xx.add(1);
  else if (res.status >= 400) http_4xx.add(1);
  check(res, { '2xx': (r) => r.status >= 200 && r.status < 300 });
}
