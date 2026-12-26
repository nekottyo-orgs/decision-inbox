import {useEffect, useLayoutEffect, useRef, useState} from 'react';
import Board from './Board.jsx';
import DecisionDesk from './DecisionDesk.jsx';
import TaskBoard from './TaskBoard.jsx';
import PullRequests from './PullRequests.jsx';

// lease_until は heartbeat のたびに伸びるので、変更の検出から外す (通知が出続けるため)。
// undo_count はこの画面が使わない。別の画面で答えて取り消しただけなら、表示は変わらず通知も要らない
const signature = value => JSON.stringify(value, (key, inner) => ['lease_until', 'undo_count'].includes(key) ? undefined : inner);
const ranks = {urgent: 0, normal: 1, later: 2};
const emptyDraft = () => ({choice: '', memo: ''});
const visibleItems = (cases, view, priority) => cases
  .filter(item => (view === 'done') === Boolean(item.answer))
  .filter(item => priority === 'all' || item.priority === priority)
  .sort((a, b) => ranks[a.priority] - ranks[b.priority] || Date.parse(a.created_at) - Date.parse(b.created_at) || a.id.localeCompare(b.id));

async function api(path, body) {
  const response = await fetch(path, body === undefined ? {cache: 'no-store'} : {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || 'サーバーに接続できませんでした');
    error.status = response.status;
    throw error;
  }
  return data;
}

export default function App() {
  const [state, setState] = useState({
    cases: [], view: 'pending', priority: 'all', selectedItem: null,
    draft: emptyDraft(), loading: true, saving: false, demo: false,
    notice: '', error: '', errorKind: '',
    screen: ['tasks', 'board', 'prs'].includes(new URLSearchParams(window.location.search).get('view'))
      ? new URLSearchParams(window.location.search).get('view') : 'decisions',
    lanes: [], taskChanges: {}, tasksLoading: true, taskError: '',
    board: null, boardLoading: true, boardError: '',
    checks: [], checksLoading: true, checksError: '',
    prs: null, prsLoading: true, prsError: '',
  });
  // PR タブの merge 依頼済みと group の開閉は、他タブへ切り替えても残す
  const [prRequested, setPrRequested] = useState(() => new Set());
  const [prToggled, setPrToggled] = useState({});
  const [verifyOpen, setVerifyOpen] = useState(false);
  const [prSelected, setPrSelected] = useState(null);
  const current = useRef(state);
  current.current = state;
  const drafts = useRef(new Map());
  const saving = useRef(false);
  const refreshing = useRef(false);
  const version = useRef(0);
  const focusDetail = useRef(false);
  const detailRef = useRef(null);
  const linkedDecision = useRef(new URLSearchParams(window.location.search).get('decision'));

  useLayoutEffect(() => {
    if (focusDetail.current) {
      detailRef.current?.focus({preventScroll: true});
      focusDetail.current = false;
    }
  });

  useEffect(() => {
    let active = true;
    async function refresh() {
      if (refreshing.current || saving.current) return;
      refreshing.current = true;
      // task / board / checks まで取得を終えるまでフラグを保持し、次のポーリングと重ねない。
      // 古い /api/checks 応答が新しい表示を後から上書きするのを防ぐ。
      try {
        await refreshAll();
      } finally {
        refreshing.current = false;
      }
    }
    async function refreshAll() {
      const requestedVersion = version.current;
      try {
        const data = await api('/api/decisions');
        if (!active || saving.current || requestedVersion !== version.current) return;
        const requestedDecision = linkedDecision.current;
        linkedDecision.current = null;
        setState(previous => {
          const changed = signature(previous.cases) !== signature(data.decisions);
          let view = previous.view;
          let selectedItem = previous.selectedItem;
          let special = '';
          if (!selectedItem) {
            const linked = data.decisions.find(item => item.id === requestedDecision);
            if (linked) view = linked.answer ? 'done' : 'pending';
            selectedItem = linked || visibleItems(data.decisions, view, previous.priority)[0] || null;
          } else if (selectedItem.answer) {
            selectedItem = data.decisions.find(item => item.id === selectedItem.id) || selectedItem;
            if (!selectedItem.answer) view = 'pending';
          } else {
            // 一覧は取り下げ済みを返さないので、未回答の判断が消えたら取り下げとみなす
            const latest = data.decisions.find(item => item.id === selectedItem.id);
            if (!latest) {
              drafts.current.delete(selectedItem.id);
              selectedItem = null;
              special = '表示中の判断は取り下げられました。';
            } else if (!latest.answer && latest.revision > selectedItem.revision) {
              selectedItem = latest;
              special = `表示中の判断が更新されました: ${latest.update_note}`;
            }
          }
          let notice = previous.notice;
          if (special) notice = special;
          else if (!previous.loading && changed) {
            const latest = data.decisions.find(item => item.id === selectedItem?.id);
            notice = selectedItem && !selectedItem.answer && signature(latest) !== signature(selectedItem)
              ? '表示中の案件に変更があります。入力を保持しています。一覧から案件を選び直すと最新の状態を確認できます。'
              : '新着または処理状態の変更があります。一覧を更新しました。';
          }
          let draft = selectedItem?.id === previous.selectedItem?.id ? previous.draft : drafts.current.get(selectedItem?.id) || emptyDraft();
          if (draft.choice && selectedItem && !selectedItem.options.some(option => option.id === draft.choice)) {
            draft = {...draft, choice: ''};
            drafts.current.set(selectedItem.id, draft);
          }
          return {...previous, cases: data.decisions, view, selectedItem, loading: false, demo: data.demo, notice, draft,
            error: previous.errorKind === 'load' ? '' : previous.error,
            errorKind: previous.errorKind === 'load' ? '' : previous.errorKind};
        });
      } catch {
        if (active) setState(previous => ({...previous, loading: false, errorKind: 'load',
          error: '案件を読み込めませんでした。表示中の内容と入力は保持しています。接続を確認してください。自動で再試行します。'}));
      }
      // task の失敗で判断の表示を止めない
      try {
        const data = await api('/api/tasks');
        if (!active) return;
        setState(previous => {
          const before = new Map(previous.lanes.flatMap(lane => lane.tasks).map(task => [task.id, task.updated_at]));
          const taskChanges = {...previous.taskChanges};
          if (!previous.tasksLoading) {
            for (const task of data.lanes.flatMap(lane => lane.tasks)) {
              if (before.get(task.id) !== task.updated_at) taskChanges[task.id] = task.updated_at;
            }
          }
          return {...previous, lanes: data.lanes, taskChanges, tasksLoading: false, taskError: ''};
        });
      } catch {
        if (active) setState(previous => ({...previous, tasksLoading: false,
          taskError: 'task を読み込めませんでした。表示中の内容は保持しています。自動で再試行します。'}));
      }
      // board の失敗でも判断と task の表示を止めない
      try {
        const data = await api('/api/board');
        if (!active) return;
        setState(previous => ({...previous, board: data, boardLoading: false, boardError: ''}));
      } catch {
        if (active) setState(previous => ({...previous, boardLoading: false,
          boardError: '所属記録を読み込めませんでした。表示中の内容は保持しています。自動で再試行します。'}));
      }
      // checks の失敗でも判断・task・board の表示を止めない
      try {
        const data = await api('/api/checks');
        if (!active) return;
        setState(previous => ({...previous, checks: data.checks, checksLoading: false, checksError: ''}));
      } catch {
        if (active) setState(previous => ({...previous, checksLoading: false,
          checksError: 'check の設定を読み込めませんでした。表示中の内容は保持しています。自動で再試行します。'}));
      }
      // PR の状態は保存済みの snapshot。失敗でも他の表示を止めない
      try {
        const data = await api('/api/pr-status');
        if (!active) return;
        setState(previous => ({...previous, prs: data, prsLoading: false, prsError: ''}));
      } catch {
        if (active) setState(previous => ({...previous, prsLoading: false,
          prsError: 'PR の状態を読み込めませんでした。表示中の内容は保持しています。自動で再試行します。'}));
      }
    }
    refresh();
    const timer = setInterval(refresh, 5000);
    return () => { active = false; clearInterval(timer); };
  }, []);

  function select(id, focus = true) {
    if (saving.current) return;
    focusDetail.current = focus;
    setState(previous => ({...previous,
      selectedItem: previous.cases.find(item => item.id === id) || null,
      draft: drafts.current.get(id) || emptyDraft(), error: '', errorKind: '',
    }));
  }

  async function requestMerge(url, headSha) {
    return api('/api/pr-merge-request', {url, head_sha: headSha});
  }

  function changeScreen(screen) {
    if (saving.current) return;
    window.history.replaceState(null, '', screen === 'decisions' ? '/' : `/?view=${screen}`);
    setState(previous => ({...previous, screen, error: '', errorKind: ''}));
  }

  function openDecision(id) {
    const item = current.current.cases.find(candidate => candidate.id === id);
    if (saving.current || !item) return;
    window.history.replaceState(null, '', '/');
    focusDetail.current = true;
    setState(previous => ({...previous, screen: 'decisions', view: item.answer ? 'done' : 'pending', priority: 'all', selectedItem: item,
      draft: drafts.current.get(id) || emptyDraft(), error: '', errorKind: ''}));
  }

  function changeView(view) {
    if (saving.current) return;
    focusDetail.current = true;
    setState(previous => {
      const selectedItem = visibleItems(previous.cases, view, previous.priority)[0] || null;
      return {...previous, view, selectedItem, draft: drafts.current.get(selectedItem?.id) || emptyDraft(), error: '', errorKind: ''};
    });
  }

  function changePriority(priority) {
    if (saving.current) return;
    setState(previous => {
      const items = visibleItems(previous.cases, previous.view, priority);
      const selectedItem = items.some(item => item.id === previous.selectedItem?.id) ? previous.selectedItem : items[0] || null;
      return {...previous, priority, selectedItem,
        draft: selectedItem?.id === previous.selectedItem?.id ? previous.draft : drafts.current.get(selectedItem?.id) || emptyDraft(),
        notice: `${items.length} 件を表示しています。`};
    });
  }

  function changeDraft(draft) {
    if (saving.current) return;
    drafts.current.set(current.current.selectedItem?.id, draft);
    setState(previous => ({...previous, draft}));
  }

  function defer() {
    if (saving.current) return;
    focusDetail.current = true;
    setState(previous => {
      const items = visibleItems(previous.cases, previous.view, previous.priority);
      const index = items.findIndex(item => item.id === previous.selectedItem?.id);
      const selectedItem = items[(index + 1) % items.length] || null;
      return {...previous, selectedItem, draft: drafts.current.get(selectedItem?.id) || emptyDraft(),
        notice: `「${previous.selectedItem?.title}」は判断待ちに残しました。入力途中の内容は、このページを開いている間は保持されます。`};
    });
  }

  async function submit() {
    const {selectedItem, draft} = current.current;
    if (saving.current || !selectedItem || selectedItem.answer || !draft.choice) return;
    if (Array.from(draft.memo).length > 2000) {
      setState(previous => ({...previous, errorKind: 'save', error: 'メモは 2,000 文字以内で入力してください。入力は保持しています。'}));
      return;
    }
    saving.current = true;
    version.current += 1;
    setState(previous => ({...previous, saving: true, error: '', errorKind: ''}));
    try {
      const updated = await api(`/api/decisions/${encodeURIComponent(selectedItem.id)}/answer`, {...draft, revision: selectedItem.revision});
      drafts.current.delete(updated.id);
      focusDetail.current = true;
      setState(previous => {
        const cases = previous.cases.map(item => item.id === updated.id ? updated : item);
        const nextItem = visibleItems(cases, previous.view, previous.priority)[0] || null;
        return {...previous, cases, selectedItem: nextItem, draft: drafts.current.get(nextItem?.id) || emptyDraft(),
          notice: `「${selectedItem.title}」の判断を保存しました。後続処理は「処理待ち」です。`};
      });
    } catch (error) {
      // 409 は他画面の回答・内容の更新・取り下げで理由が違うので、サーバーの文言をそのまま出す
      setState(previous => ({...previous, errorKind: 'save', error: error.status === 409
        ? `${error.message}。入力はこの画面に残しています。一覧から案件を選び直して、最新の状態を確認してください。`
        : `判断を保存できませんでした。入力はこの画面に残っています。${error.message}。接続を確認して再試行してください。`}));
    } finally {
      saving.current = false;
      setState(previous => ({...previous, saving: false}));
    }
  }

  async function revise(action) {
    const {selectedItem} = current.current;
    if (saving.current || !selectedItem?.answer) return;
    const answer = selectedItem.answer;
    if (action === 'undo' ? !answer.can_undo : !['blocked', 'failed'].includes(answer.status)) return;
    saving.current = true;
    version.current += 1;
    setState(previous => ({...previous, saving: true, error: '', errorKind: ''}));
    try {
      const body = {decided_at: answer.decided_at};
      if (action === 'retry') body.reported_at = answer.reported_at;
      const updated = await api(`/api/decisions/${encodeURIComponent(selectedItem.id)}/${action}`, body);
      const draft = action === 'undo' ? {choice: answer.choice, memo: answer.memo} : emptyDraft();
      if (action === 'undo') drafts.current.set(updated.id, draft);
      focusDetail.current = true;
      setState(previous => ({...previous,
        cases: previous.cases.map(item => item.id === updated.id ? updated : item),
        view: action === 'undo' ? 'pending' : 'done', selectedItem: updated, draft,
        notice: action === 'undo' ? '回答を取り消し、判断待ちへ戻しました。候補とメモは下書きに残しています。' : '再処理を依頼しました。依頼元の処理を待っています。',
      }));
    } catch (error) {
      setState(previous => ({...previous, errorKind: 'save',
        error: `${action === 'undo' ? '回答を取り消せませんでした' : '再処理を依頼できませんでした'}。${error.message}。表示と入力は保持しています。最新の状態を確認してください。`}));
    } finally {
      saving.current = false;
      setState(previous => ({...previous, saving: false}));
    }
  }

  return <DecisionDesk
    items={visibleItems(state.cases, state.view, state.priority)}
    counts={{pending: state.cases.filter(item => !item.answer).length, done: state.cases.filter(item => item.answer).length}}
    selectedItem={state.selectedItem} view={state.view} priority={state.priority} draft={state.draft}
    loading={state.loading} saving={state.saving} demo={state.demo} notice={state.notice} error={state.error}
    detailRef={detailRef} onViewChange={changeView} onPriorityChange={changePriority} onSelect={select}
    onDraftChange={changeDraft} onSubmit={submit} onDefer={defer}
    onUndo={() => revise('undo')} onRetry={() => revise('retry')}
    screen={state.screen} onScreenChange={changeScreen} prCount={state.prs?.available ? state.prs.groups.flatMap(group => group.prs).filter(row => row.mergeable).length : 0}
    prView={<PullRequests data={state.prs} loading={state.prsLoading} error={state.prsError} onMergeRequest={requestMerge}
      requested={prRequested} setRequested={setPrRequested} toggled={prToggled} setToggled={setPrToggled} verifyOpen={verifyOpen} setVerifyOpen={setVerifyOpen} selected={prSelected} setSelected={setPrSelected} />}
    taskError={state.taskError}
    waitingTasks={state.lanes.filter(lane => ['human_decision', 'human_action'].includes(lane.id)).reduce((sum, lane) => sum + lane.tasks.length, 0)}
    board={<TaskBoard lanes={state.lanes} changes={state.taskChanges} loading={state.tasksLoading} onOpenDecision={openDecision} />}
    boardUnread={state.board?.unread || null}
    boardView={<Board board={state.board} lanes={state.lanes} decisions={state.cases}
      checks={state.checks} checksLoading={state.checksLoading} checksError={state.checksError}
      loading={state.boardLoading} error={state.boardError} onOpenDecision={openDecision} />}
  />;
}
