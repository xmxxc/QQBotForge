// QQBotForge update page. Imports use the bundled Vue and API client at /web/assets/.
import {az as h, r as ref, o as onMounted, ag as onUnmounted} from './vendor.js';
import {r as unwrap, i as api} from './index.js';

const Update = {
  __name: 'Update',
  __scopeId: 'data-v-0f90cad8',
  setup() {
    const version = ref({}), check = ref({}), changes = ref([]), progress = ref({});
    const busy = ref(false), error = ref('');
    let disposed = false;
    const messageOf = e => e.normalizedMessage || e.message;
    async function refreshStatus() {
      const [nextVersion, nextCheck] = await Promise.all([
        api.get('/api/update/version'), api.get('/api/update/check')
      ]);
      if (disposed) return;
      const result = unwrap(nextCheck) || {};
      version.value = unwrap(nextVersion) || {};
      check.value = result.error ? {...result, can_update: false} : result;
      if (result.error) throw new Error(result.error);
      error.value = '';
    }
    async function refreshProgress() {
      const result = unwrap(await api.get('/api/update/progress')) || {};
      if (!disposed) progress.value = result;
      return result;
    }
    function unavailable(e) {
      if (disposed) return;
      error.value = messageOf(e);
      check.value = {...check.value, can_update: false};
      // An unreachable service is unknown, not evidence of an active update.
      progress.value = {...progress.value, is_updating: false};
    }
    async function pollUpdate() {
      let failures = 0, settled = false;
      try {
        while (!disposed) {
          await new Promise(resolve => setTimeout(resolve, 1000));
          if (disposed) return;
          try {
            const current = settled ? progress.value : await refreshProgress();
            if (disposed) return;
            if (!current.is_updating && ['idle', 'completed', 'failed'].includes(current.stage)) {
              settled = true;
              await refreshStatus();
              return;
            }
            failures = 0;
          } catch (e) {
            if (disposed) return;
            error.value = messageOf(e);
            // Bound consecutive transport/status failures; manual check can recover.
            if (++failures >= 60) { unavailable(e); return; }
          }
        }
      } finally { if (!disposed) busy.value = false; }
    }
    async function checkUpdate() {
      if (disposed || busy.value) return;
      busy.value = true;
      error.value = '';
      try {
        const current = await refreshProgress();
        if (disposed) return;
        if (current.is_updating) { await pollUpdate(); return; }
        await refreshStatus();
      } catch (e) { unavailable(e); }
      finally { if (!disposed) busy.value = false; }
    }
    async function startUpdate() {
      if (disposed || busy.value || !check.value.can_update) return;
      busy.value = true;
      error.value = '';
      try {
        await api.post('/api/update/start', {version: check.value.latest_version});
        if (!disposed) await pollUpdate();
      } catch (e) { unavailable(e); }
      finally { if (!disposed) busy.value = false; }
    }
    onMounted(async () => {
      await Promise.all([
        checkUpdate(),
        (async () => {
          try {
            const result = unwrap(await api.get('/api/update/changelog')) || [];
            if (!disposed) changes.value = result;
          } catch (e) { if (!disposed) error.value = messageOf(e); }
        })()
      ]);
    });
    onUnmounted(() => { disposed = true; });
    const stat = (label, value) => h('div', {class: 'ui-stat c-blue'}, [
      h('div', {class: 'ui-stat-label'}, label), h('div', {class: 'ui-stat-val', style: 'overflow-wrap:anywhere;font-size:15px'}, String(value))
    ]);
    return () => {
      const branch = check.value.source?.branch || version.value.source?.branch;
      const reminder = version.value.recovery_reminder || '';
      return h('div', {class: 'upd-page'}, [
        h('div', {class: 'ui-stat-grid upd-stats'}, [
          stat('更新源', branch ? 'xmxxc/QQBotForge · ' + branch : '—'),
          stat('当前提交', check.value.current_version || version.value.version || 'unknown'),
          stat((branch || '目标') + ' 提交', check.value.latest_version || '—'),
          stat('CI 状态', check.value.ci_status || 'unknown'),
          stat('提交差距', check.value.gap == null ? '无法比较' : `${check.value.gap} 个提交`)
        ]),
        h('div', {class: 'upd-card'}, [
          h('div', {class: 'upd-card-header'}, '手动更新'),
          h('div', {class: 'upd-card-actions'}, [
            h('button', {class: 'btn', onClick: checkUpdate, disabled: busy.value || !!progress.value.is_updating}, '检查更新'),
            h('button', {class: 'btn btn-primary', onClick: startUpdate,
              disabled: busy.value || !!progress.value.is_updating || !check.value.can_update}, '更新到最新')
          ]),
          h('p', null, '更新前自动备份 SQLite 数据库，切换后自动重启；WS 验证失败会回滚。'),
          h('p', null, check.value.relation === 'diverged' ? '当前提交与 ' + (branch || '目标分支') + ' 无后续关系，无法更新。' : ''),
          reminder ? h('p', null, reminder) : null,
          error.value ? h('div', {class: 'upd-error'}, error.value) : null,
          progress.value.message ? h('div', {class: 'upd-progress-msg'}, reminder ? progress.value.message.split(reminder).join('').trim() : progress.value.message) : null,
          progress.value.backup_path ? h('p', null, `数据库备份：${progress.value.backup_path}`) : null
        ]),
        h('div', {class: 'upd-card'}, [
          h('div', {class: 'upd-card-header'}, [
            h('span', {class: 'upd-title'}, (branch || '') + ' 更新日志'),
            branch ? h('a', {href: 'https://github.com/xmxxc/QQBotForge/tree/' + encodeURIComponent(branch), target: '_blank', rel: 'noopener noreferrer'}, 'GitHub') : null
          ]),
          h('div', {class: 'upd-log-wrap'}, [
            h('div', {class: 'upd-log-list'}, changes.value.map(commit => h('div', {class: 'upd-log-item', key: commit.full_sha || commit.sha}, [
            h('code', null, commit.sha), h('div', {class: 'upd-log-msg'}, commit.message),
            h('div', {class: 'upd-log-date'}, commit.date)
            ])))
          ])
        ])
      ]);
    };
  }
};
export default Update;
