import { describe, expect, it } from 'vitest';
import { groups, operationNames, routeTab, runIdFromHash, stageNames, taskErrorNames } from '../src/core/model';
import { bytes, describeCron, redactText, validateCron } from '../src/core/format';

describe('fixed public model', () => {
  it('preserves three Plan A groups, eleven management routes, aliases and bounded deep links', () => {
    expect(groups).toHaveLength(3);
    expect(groups.flatMap((group) => group[2])).toHaveLength(11);
    expect(routeTab('#admin')).toBe('admin');
    expect(routeTab('#tasks')).toBe('automation');
    expect(routeTab('#storage')).toBe('overview');
    expect(routeTab('#settings')).toBe('configuration');
    expect(routeTab('#discover')).toBe('cinema');
    expect(runIdFromHash('#tasks/run-1')).toBe('run-1');
    expect(runIdFromHash('#tasks/id?token=secret')).toBe('');
    expect(Object.keys(operationNames)).toHaveLength(21);
  });
  it('redacts upstream URLs and credentials while retaining readable measurements', () => {
    expect(redactText('https://example.test/private Bearer synthetic-only __puus=fake')).not.toMatch(/example|synthetic|fake/);
    expect(bytes(1024)).toBe('1 KiB');
  });
  it('names safe automation error codes without exposing raw upstream diagnostics', () => {
    expect(stageNames.airing_item_failure).toBe('追更条目未完成');
    expect(taskErrorNames.upstream_unavailable).toBe('上游服务暂时不可用');
  });
  it('validates and describes cron without enabling any scheduler', () => {
    expect(describeCron('0 3 * * *')).toBe('每天 03:00');
    expect(describeCron('*/15 * * * *')).toBe('每 15 分钟');
    expect(describeCron('0 3 * * 1')).toBe('每周一 03:00');
    for (const value of ['60 2 * * *', '0 24 * * *', '*/0 * * * *', '0 3 0 * *', '0 3 * * 8']) {
      expect(validateCron(value)).toBe(false);
    }
    expect(validateCron('0 2 1-8/2 * 1,3')).toBe(true);
  });
});
