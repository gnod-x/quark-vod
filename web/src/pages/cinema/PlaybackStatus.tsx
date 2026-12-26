import { Icon } from '../../components/Icons';
import { LocalNotice, safePublicUrl, state } from '../settings/pageSupport';
import { navigate } from '../../state/router';
import { terminal, type useCinema } from './useCinema';

const stages: Record<string, [string, string]> = {
  queued: ['任务已排队', '等待服务端处理，可以留在这里查看进度。'],
  checking: ['正在核对文件', '打开分享并核对作品、季集和目标文件。'],
  saving: ['正在转存', '等待网盘返回转存结果，请勿重复提交。'],
  preparing: ['正在准备播放', '正在转存或检查播放入口，完成后显示播放器入口。'],
  submitted: ['等待转存结果', '服务端已提交，正在等待结果并检查播放入口。'],
  ready: ['播放入口已就绪', '入口读取检查已通过，选择播放器开始观看。'],
  preserved: ['保留原有播放入口', '本次没有重新转存，也没有重新验证入口可读性。可试播或在 Jellyfin 中核实。'],
  failed: ['点播未完成', '请先查看原因和转存记录，再决定是否重新查找片源。'],
};
const phases: Record<string, [string, string]> = {
  searching: ['正在检索片源', '检索并排序候选。此时尚未转存文件。'],
  submitting: ['正在提交点播任务', '正在向服务端提交所选片源，请稍候。'],
  expanding: ['正在读取包内文件', '只查找当前作品和季集对应的文件。'],
  subscribing: ['正在订阅本季', '订阅提交后，可在“待上架与追更”中查看。'],
  unsubscribing: ['正在取消本季追更', '保留片库文件和历史排期。'],
  confirming: ['等待换源确认', '确认框中会列出新片源、季集和换源原因。'],
  populating: ['正在同步本季占位', '只写入零空间的片库入口，不会重复转存文件。'],
};
const flowSteps = ['检索候选', '核验匹配', '云端转存', '播放就绪'];
export function PlaybackStatus({ cinema }: { cinema: ReturnType<typeof useCinema> }) {
  const { job, activity, player, playerUrl, playerNotice, setPlayerNotice, preview, poll } = cinema;
  const status = job?.data?.state || 'queued';
  const stage = activity ? phases[activity.phase] : job ? stages[status] || ['正在处理任务', '正在等待服务端更新状态。']
    : ['选好季集，准备播放', '点击「一键智能点播」，或从候选列表手动选择片源。'];
  const running = Boolean(activity || job && !terminal(job));
  const jellyfin = safePublicUrl(job?.data?.jellyfin_url);
  const playable = Boolean(job?.data && ['ready', 'preserved'].includes(status));
  const tone = status === 'failed' ? 'error' : status === 'preserved' ? 'warning' : status === 'ready' ? 'success' : 'info';
  const activityStep: Record<string, number> = { searching: 0, expanding: 1, submitting: 2 };
  const jobStep: Record<string, number> = { queued: 0, checking: 1, saving: 2, preparing: 2, submitted: 2, ready: 3, preserved: -1 };
  const currentStep = activity ? activityStep[activity.phase] ?? -1 : job ? jobStep[status] ?? -1 : -1;
  return <aside id="cinemaPlaybackStatus" class={'section stack cinema-playback ' + (job ? tone : '')}
    tabIndex={-1} aria-label="点播进度">
    <div class="section-head"><h2>点播进度</h2>{running && <span class="chip running">处理中</span>}</div>
    <ol class="cinema-steps" aria-label="点播流程">
      {flowSteps.map((label, index) => <li key={label}
        class={index < currentStep ? 'is-complete' : index === currentStep ? 'is-current' : ''}
        aria-current={index === currentStep ? 'step' : undefined}>
        <span aria-hidden="true">{index < currentStep ? <Icon name="check" /> : index + 1}</span><small>{label}</small>
      </li>)}
    </ol>
    <div class="cinema-stage" role="status" aria-live="polite" aria-atomic="true">
      <span class={'cinema-stage-icon ' + (running ? 'is-spinning' : '')}>
        <Icon name={running ? 'refresh' : status === 'failed' || status === 'preserved' ? 'warning' : job ? 'check' : 'play'} />
      </span>
      <div><strong>{stage[0]}</strong><p class="muted">{stage[1]}</p></div>
    </div>

    {activity?.sourceName && <p class="cinema-active-source muted">{activity.sourceName}</p>}
    <section id="cinemaTask" class="stack" hidden={!job}>
      <div class="cinema-task-meta"><strong id="cinemaTaskTitle">{job?.title || '点播任务'}</strong>
        {job && <span class="muted">{state(status)} · 任务 {job.id}</span>}</div>
      {job?.sourceName && <p class="cinema-active-source muted">片源：{job.sourceName}</p>}
      <LocalNotice id="cinemaTaskMessage" value={{ text: job?.message || '', tone }} />
      <LocalNotice id="cinemaPollMessage" value={{ text: job?.pollError || '', tone: 'warning' }} />
      <div class="toolbar cinema-player-actions">
        <button id="cinemaPreview" type="button" class="button button-primary"
          hidden={!playable || !job?.data?.play_url} onClick={preview}><Icon name="play" />立即试播</button>
        <a id="cinemaJellyfin" class="button button-secondary" hidden={!playable || !jellyfin}
          href={jellyfin} target="_blank" rel="noopener noreferrer"><Icon name="external" />在 Jellyfin 播放</a>
        <button id="cinemaRetryStatus" type="button" class="button-ghost" disabled={!job}
          onClick={() => { if (job) void poll(job.id); }}><Icon name="refresh" />刷新状态</button>
        <button type="button" class="button-secondary" hidden={status !== 'failed'}
          onClick={() => void navigate('#transfers')}>查看转存记录</button>
      </div>
      <video ref={player} id="cinemaPlayer" class="cinema-player" controls playsInline hidden={!playerUrl} src={playerUrl || undefined}
        onPlaying={() => setPlayerNotice({ text: '浏览器已开始播放。', tone: 'success' })}
        onError={() => setPlayerNotice({ text: '浏览器暂时无法播放此文件。可在 Jellyfin 中尝试，或刷新任务状态后重试。', tone: 'warning' })} />
      <LocalNotice id="cinemaPlayerMessage" value={playerNotice} />
    </section>
  </aside>;
}
