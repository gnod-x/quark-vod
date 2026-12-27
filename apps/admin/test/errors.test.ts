import { describe, expect, it } from 'vitest';
import { catalog, errorCode, friendly } from '../src/core/errors';

describe('public error catalog', () => {
  it('explains how to recover when the request origin is rejected', () => {
    const message = friendly({ detail: 'csrf_rejected' }, 403);
    expect(message).toContain('请求来源未通过校验');
    expect(message).toContain('从原管理入口重新打开');
  });
  it('maps every catalog entry to fixed cause and recovery copy', () => {
    expect(Object.keys(catalog).length).toBeGreaterThan(197);
    for (const [code, message] of Object.entries(catalog)) {
      const rendered = friendly({ code }, 400);
      expect(rendered.startsWith(message + ' ')).toBe(true);
      expect(rendered.slice(message.length).trim()).toMatch(/[一-龥]+.*。$/);
    }
  });
  it.each([
    ['digest_mismatch', 409, '没有可认领的对象或预检摘要已变化，本次未写入归属文件。',
      '请重新预检，核对候选范围后再使用新摘要确认认领。'],
    ['cinema_inspect_busy', 429, '片源检查通道繁忙，请稍后重试。',
      '后台正在批量核对其他分享，请等待几秒后再点开文件列表。'],
    ['cinema_candidates_expired', 410, '当前片源候选已过期，请重新检索片源。',
      '请点击“查找片源”或“智能点播”刷新候选列表后再操作。'],
    ['cinema_saved_entry_no_files', 400, '已保存的本地复用条目无需展开分享文件。',
      '可直接点播已保存视频，或选择下方网盘分享候选查看包内文件。'],
    ['pin_protected_by_subscription', 409, '该作品正处于追更订阅保护中，不能直接移除保护标记。',
      '如需停止保护，请先在影院详情或“我的追更”页面取消对应季的追更订阅。'],
    ['ambiguous_pin_match', 409, '匹配到多部同名或衍生保护作品，已阻止批量误删。',
      '请先点击“刷新保护状态”，再按具体作品条目单独取消保护。'],
  ] as const)('explains %s and its specific recovery action', (code, status, cause, action) => {
    expect(friendly({ code }, status)).toBe(`${cause} ${action}`);
    expect(friendly({ detail: { code } }, status)).toBe(`${cause} ${action}`);
  });
  it('explains failure to persist a logout without echoing server data', () => {
    const message = friendly({ code: 'session_store_unavailable', error: '/private/path' }, 503);
    expect(message).toContain('会话吊销');
    expect(message).toContain('数据目录权限');
    expect(message).not.toContain('/private/path');
  });
  it('prefers stable code and never echoes untrusted upstream text', () => {
    const data = { code: 'search_revision_conflict', error: 'https://private.test/secret' };
    expect(errorCode(data)).toBe('search_revision_conflict');
    expect(friendly({ code: 'constructor' }, 409)).toBe(friendly({}, 409));
    expect(friendly({ code: 'cinema_inspect_busy' }, 401)).toBe(friendly({ code: 'unauthorized' }));
    expect(friendly(data, 409)).toContain('搜索源配置');
    expect(friendly({ error: '/private/path token=secret' }, 500)).not.toContain('secret');
    expect(friendly({ code: 'notification_rate_limited' }, 429, { retryAfter: '17' })).toContain('17');
  });
  it('explains an active OAuth poll and the same ASCII token policy as setup', () => {
    expect(friendly({ code: 'oauth_poll_in_progress' }, 409)).toContain('授权状态正在检查');
    expect(friendly({ code: 'invalid_admin_token' }, 400)).toContain('16 至 256 个可见 ASCII');
    expect(friendly({ code: 'invalid_admin_token' }, 400)).toContain('不能使用中文');
  });
});
