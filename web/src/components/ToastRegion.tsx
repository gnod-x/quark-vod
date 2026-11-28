import { notices, dismissNotice } from '../state/feedback';
import { Icon } from './Icons';

export function ToastRegion() {
  return <div id="notice" className="toast-region" role="status" aria-live="polite" aria-atomic="false">
    {notices.value.map((notice) => <div key={notice.id} className={'toast ' + notice.tone}>
      <span>{notice.message}</span>
      <button type="button" className="icon-button" aria-label="关闭提示" onClick={() => dismissNotice(notice.id)}>
        <Icon name="close" />
      </button>
    </div>)}
  </div>;
}
