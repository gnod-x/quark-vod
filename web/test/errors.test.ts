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
      expect(friendly({ code }, 400)).toContain(message.replace(/。$/, ''));
      expect(friendly({ code }, 400)).toMatch(/请|不能|不要/);
    }
  });
  it('prefers stable code and never echoes untrusted upstream text', () => {
    const data = { code: 'search_revision_conflict', error: 'https://private.test/secret' };
    expect(errorCode(data)).toBe('search_revision_conflict');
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
