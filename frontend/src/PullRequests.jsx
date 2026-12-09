import { Fragment, useEffect, useState } from 'react';
import { dateText, safeUrl } from './DecisionDesk.jsx';

// 表示の語彙は app.py の PR_*_LABELS と揃える
const reviewLabels = { APPROVED: '承認済', CHANGES_REQUESTED: '変更要求', REVIEW_REQUIRED: 'レビュー待ち', NONE: 'なし' };
const ciLabels = { SUCCESS: '成功', FAILURE: '失敗', ERROR: '失敗', PENDING: '実行中', EXPECTED: '実行中', NONE: 'なし' };
const selfReviewLabels = { current: '済 (現 head)', stale: '古い head', none: '記録なし', unknown: '不明' };
const mergeKey = row => `${row.url} ${row.head_sha}`;
const verifyWords = { failed: '失敗', pending: '残作業', settled: '済', done: '済', none: '不要', unrecorded: '記録なし', ok: '済', ng: '失敗', todo: '残作業' };

function age(updatedAt) {
  const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(updatedAt)) / 60000));
  if (Number.isNaN(minutes)) return { text: '', fresh: false };
  const text = minutes >= 1440 ? `${Math.floor(minutes / 1440)} 日前` : minutes >= 60 ? `${Math.floor(minutes / 60)} 時間前` : `${minutes} 分前`;
  return { text: `記録 ${text}`, fresh: minutes <= 10 };
}

function EnvText({ name, env }) {
  const runs = (env.run_urls || []).map(safeUrl).filter(Boolean);
  const detail = [env.summary, env.reason].filter(Boolean).join(' / ');
  return <span>{name}: {verifyWords[env.state] || env.state} {detail}{runs.map(run => <Fragment key={run}> <a href={run} target="_blank" rel="noopener noreferrer">{run.replace(/^https?:\/\//, '').slice(0, 60)}</a></Fragment>)}{env.prs?.length > 0 && ` (${env.prs.map(url => '#' + url.split('/').pop()).join(' ')})`}</span>;
}

function VerifyRow({ entry }) {
  const { text, fresh } = age(entry.updated_at);
  const items = ['stg', 'prod'].flatMap(name => (entry[name].items || []).map(item => `${name} ${verifyWords[item.result] || item.result} ${item.label}`));
  return <li className="pr-row verify-row" data-verify={entry.key}>
    <span className="pr-title">{fresh && '更新 '}{verifyWords[entry.state]} {entry.change || entry.prs[0].title}
      {' '}(PR: {entry.prs.map(pr => <a key={pr.url} href={safeUrl(pr.url) || undefined} target="_blank" rel="noopener noreferrer"> #{pr.number}</a>)})</span>
    <span className="pr-detail"><EnvText name="stg" env={entry.stg} /> | <EnvText name="prod" env={entry.prod} />  {text}</span>
    {items.length > 0 && <ul className="verify-items">{items.map((item, index) => <li key={`${index} ${item}`}>{item}</li>)}</ul>}
  </li>;
}

// 要対応 (失敗・残作業) の行は常に出し、記録上は残作業なし (settled) は <details> に畳む。導出は app.py の pr_status_data の verification
function Verification({ data, open, setOpen }) {
  const entries = data?.verification?.entries || [];
  if (!entries.length) return null;
  const failed = entries.filter(entry => entry.state === 'failed').length;
  const pending = entries.filter(entry => entry.state === 'pending').length;
  const settled = entries.filter(entry => entry.state === 'settled');
  return <section id="pr-verification" className="pr-verification" aria-label="merge 後の確認">
    <h2>merge 後の確認: 要対応 {failed + pending} 件 (失敗 {failed} / 残作業 {pending})</h2>
    <ul className="verify-list">{entries.filter(entry => entry.state !== 'settled').map(entry => <VerifyRow key={entry.key} entry={entry} />)}</ul>
    {settled.length > 0 && <details open={open} onToggle={event => setOpen(event.currentTarget.open)}>
      <summary>記録上は残作業なし {settled.length} 件</summary>
      <ul className="verify-list">{settled.map(entry => <VerifyRow key={entry.key} entry={entry} />)}</ul>
    </details>}
  </section>;
}

// 状態は保存済みの snapshot の読み取りだけ (GitHub へは問い合わせない)。merge は実行せず、窓口へ依頼を送る
export default function PullRequests({ data, loading, error, onMergeRequest, requested, setRequested, toggled, setToggled, verifyOpen, setVerifyOpen, selected, setSelected }) {
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  // requested / toggled / selected は他タブへ切り替えても残すため App が持つ。初期は API の group.collapsed (app.py の PR_COLLAPSED_OWNERS)で、人が開閉した repo だけ上書きする
  const groups = data?.groups || [];
  const expanded = group => toggled[group.repo] ?? !group.collapsed;
  const rows = groups.flatMap(group => expanded(group) ? group.prs : []);
  const groupOf = row => groups.find(group => group.prs.includes(row));
  const current = rows.find(row => row.url === selected) || rows[0] || null;

  function toggle(group, open = !expanded(group)) {
    setToggled(previous => ({ ...previous, [group.repo]: open }));
    if (!open && current && groupOf(current) === group) setSelected(null);
  }

  const idOf = row => `pr-${rows.indexOf(row)}`;

  useEffect(() => {
    if (current) document.getElementById(idOf(current))?.scrollIntoView?.({ block: 'nearest' });
  }, [current?.url]);

  function move(direction) {
    if (!rows.length) return;
    const index = Math.max(0, Math.min(rows.indexOf(current) + direction, rows.length - 1));
    setSelected(rows[index].url);
    setMessage('');
  }

  function open(row) {
    const url = safeUrl(row.url);
    if (url) window.open(url, '_blank', 'noopener,noreferrer');
  }

  async function merge(row) {
    if (busy || !row.mergeable || !row.head_sha || requested.has(mergeKey(row))) return;
    if (!window.confirm(`#${row.number} ${row.title} の merge を窓口へ依頼しますか？\n実行は窓口が条件を確かめて行います。`)) return;
    setBusy(true);
    try {
      const result = await onMergeRequest(row.url, row.head_sha);
      setRequested(previous => new Set(previous).add(mergeKey(row)));
      setMessage(`窓口 ${result.run_id} へ merge を依頼しました。実行は窓口が条件を確かめて行います。`);
    } catch (failure) {
      setMessage(`merge を依頼できません: ${failure.message}`);
    } finally {
      setBusy(false);
    }
  }

  function onKeyDown(event) {
    // 行の中のボタンやリンクの Enter は、そちらの操作として扱う
    if (event.target !== event.currentTarget) return;
    if (event.key === 'ArrowDown') { event.preventDefault(); move(1); }
    else if (event.key === 'ArrowUp') { event.preventDefault(); move(-1); }
    else if (event.key === 'ArrowLeft' && current) { event.preventDefault(); toggle(groupOf(current), false); }
    else if (event.key === 'Enter' && current) { event.preventDefault(); open(current); }
  }

  if (!data) return <p className="task-empty">{error || (loading ? 'PR を読み込んでいます。' : '')}</p>;
  if (!data.available) return <>
    <Verification data={data} open={verifyOpen} setOpen={setVerifyOpen} />
    <p className="task-empty" id="pr-unavailable">{data.reason}</p>
    {error && <p className="board-post-error" role="alert">{error}</p>}
  </>;
  const total = data.groups.reduce((sum, group) => sum + group.total, 0);
  const mergeable = data.groups.reduce((sum, group) => sum + group.mergeable, 0);
  return <div id="pr-board" className="pr-board">
    <Verification data={data} open={verifyOpen} setOpen={setVerifyOpen} />
    <p className="pr-summary">
      {total} 件 / merge 可 {mergeable} 件 / 取得 <time dateTime={data.fetched_at}>{dateText(data.fetched_at)}</time> ({Math.floor(data.age_seconds / 60)} 分前)
      {data.stale && <strong className="pr-warn"> [取得が止まっている可能性]</strong>}
      {!data.complete && <strong className="pr-warn"> [一部のみ]</strong>}
    </p>
    <div id="pr-notice" className="desk-notice" role="status" aria-live="polite" aria-atomic="true">{message}</div>
    {error && <p className="board-post-error" role="alert">{error}</p>}
    {!total && <p className="task-empty">open の PR はありません。</p>}
    <div className="pr-list" tabIndex={0} role="listbox" aria-label="自分の PR 一覧 (上下キーで選択、Enter でブラウザで開く、左キーで group を畳む)"
      aria-activedescendant={current ? idOf(current) : undefined} onKeyDown={onKeyDown}>
      {groups.map(group => <section key={group.repo} aria-label={group.repo}>
        <h2><button type="button" className="pr-group" aria-expanded={expanded(group)} onClick={() => toggle(group)}>
          {expanded(group) ? '▾' : '▸'} {group.repo}
          {!expanded(group) && ` (${group.total} 件 / merge 可 ${group.mergeable} / ブロッカーあり ${group.total - group.mergeable})`}
        </button></h2>
        {(expanded(group) ? group.prs : []).map(row => {
          const active = row === current;
          const done = requested.has(mergeKey(row));
          return <div key={row.url} id={idOf(row)} role="option" aria-selected={active} data-pr={row.url}
            className={active ? 'pr-row selected' : 'pr-row'} onClick={() => { setSelected(row.url); setMessage(''); }}>
            <span className="pr-title">{active ? '> ' : ''}<a href={safeUrl(row.url) || undefined} target="_blank" rel="noopener noreferrer">#{row.number} {row.title}</a>{done && ' [merge 依頼済み]'}</span>
            <span className="pr-detail">{row.draft ? 'draft' : 'open'} / review {reviewLabels[row.review_decision] || row.review_decision} / CI {ciLabels[row.checks] || row.checks} / self review {selfReviewLabels[row.self_review]}</span>
            <span className="pr-detail">止めているもの: {row.blockers.length ? row.blockers.join(' / ') : 'merge 可'}</span>
            {active && <button type="button" className="pr-merge" disabled={!row.mergeable || !row.head_sha || done || busy} onClick={() => merge(row)}>
              {done ? 'merge 依頼済み' : 'merge を窓口へ依頼'}</button>}
          </div>;
        })}
      </section>)}
    </div>
  </div>;
}
