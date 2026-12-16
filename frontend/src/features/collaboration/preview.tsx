// Standalone review entry. Never imported by main.tsx or connected to the Hub.
import {useState} from 'react';
import {createRoot} from 'react-dom/client';
import '../../style.css';
import {Icon} from '../../components/Icon';
import {CollaborationBoard} from './CollaborationBoard';
import {taskKey, type TaskDetailData} from './boardModel';
import type {TaskAction} from './TaskDetail';
import {previewTasks, projects} from './previewData';

function Preview() {
  const [tasks, setTasks] = useState(previewTasks);
  const [scope, setScope] = useState('hub');
  const [version, setVersion] = useState(0);
  const [dark, setDark] = useState(false);
  function navigate(id: string) {
    setScope(id);
    setVersion(v => v + 1);
    window.scrollTo(0, 0);
  }
  async function simulate(task: TaskDetailData, action: TaskAction) {
    const approved = action === 'approve';
    const title = approved ? '已授权，等待执行' : action === 'reject' ? '已拒绝提案' : '已取消任务';
    setTasks(previous => previous.map(item => taskKey(item) !== taskKey(task) ? item : {
      ...item, state: approved ? 'authorized' : 'cancelled', action:title, elapsed:'刚刚', wait:undefined,
      summary: '[交互示例] ' + item.project + ' · #' + item.id + ' · ' + item.goal + ' · ' + title,
      events:[...item.events, {seq:(item.events.at(-1)?.seq ?? 0) + 1, time:'刚刚', actor:'本机用户', title}],
    }));
  }
  return <div className="shell cb-preview">
    <aside className="sidebar">
      <div className="brand"><span className="brand-mark"><Icon/></span><span>Memory Hub<small>本机记忆工作区</small></span></div>
      <div className="project-heading"><span>项目范围</span></div>
      <nav aria-label="项目范围选择">
        {[{id:'',name:'全部项目'}, ...projects].map(project =>
          <button key={project.id} className={'project-item' + (scope === project.id ? ' active' : '')}
            aria-pressed={scope === project.id} onClick={() => navigate(project.id)}>
            <span className="project-initial">{project.id ? project.name[0] : <Icon name="layers"/>}</span>
            <span>{project.name}</span>
          </button>)}
      </nav>
      <div className="sidebar-secondary">
        <button className="new-project global-settings selected" aria-current="page" onClick={() => navigate(scope)}>
          <Icon name="layers"/>协作看板
        </button>
        <label className="appearance-setting">外观
          <select value={dark ? 'dark' : 'light'} onChange={event => {
            setDark(event.target.value === 'dark');
            document.documentElement.dataset.theme = event.target.value;
          }}><option value="light">亮色</option><option value="dark">暗色</option></select>
        </label>
      </div>
    </aside>
    <main className="workspace">
      <header className="topbar">
        <div><span className="breadcrumb">工作区 / Agent 协作</span><h1>协作看板</h1></div>
        <button className="button" onClick={() => {setTasks(previewTasks); navigate('hub');}}><Icon name="sync"/>重置示例</button>
      </header>
      <div className="workspace-heading"><p>交互预览 · 仅含示例数据，所有操作仅在本页模拟。</p></div>
      <CollaborationBoard key={version} tasks={tasks} projects={projects} projectId={scope}
        onProject={setScope} onAction={simulate}/>
    </main>
  </div>;
}

createRoot(document.getElementById('root')!).render(<Preview/>);
