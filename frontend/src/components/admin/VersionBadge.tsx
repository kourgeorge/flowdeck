import { useEffect, useState } from 'react';
import { adminApi, type AdminVersionInfo } from '../../services/adminApi';

const fmtDate = (iso: string) => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' });
};
const fmtTime = (iso: string) => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' });
};

export default function VersionBadge() {
  const [info, setInfo] = useState<AdminVersionInfo | null>(null);
  const [failed, setFailed] = useState(false);
  const frontend = __APP_COMMIT__;

  useEffect(() => {
    let current = true;
    adminApi.getVersion().then(v => { if (current) setInfo(v); }).catch(() => { if (current) setFailed(true); });
    return () => { current = false; };
  }, []);

  if (failed) return <div className="px-6 md:px-8 pt-2 text-xs text-slate-500">version unavailable</div>;
  if (!info) return null;

  const mismatch = frontend !== 'unknown' && info.commit !== 'unknown' && !info.commit.startsWith(frontend) && !frontend.startsWith(info.commit);
  const title = [
    `Backend: ${info.version}, commit ${info.commit}${info.dirty ? ' (uncommitted changes)' : ''}`,
    `Branch: ${info.branch}`,
    `Commit date: ${info.commit_date}`,
    `Process started: ${info.started_at}`,
    `Frontend build: ${frontend} (${__APP_BUILD_TIME__})`,
  ].join('\n');

  return (
    <div className="px-6 md:px-8 pt-2 text-xs text-slate-500" title={title}>
      v {info.commit}{info.dirty ? '*' : ''} · {info.commit_date === 'unknown' ? 'unknown date' : fmtDate(info.commit_date)} · started {fmtTime(info.started_at)}
      {mismatch && <span className="ml-2 text-amber-400">frontend and backend are on different versions</span>}
    </div>
  );
}
