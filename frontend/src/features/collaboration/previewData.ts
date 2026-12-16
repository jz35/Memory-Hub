import type {TaskDetailData, TaskEvent} from './boardModel';

export const projects = [
  {id: 'hub', name: 'Memory Hub'},
  {id: 'notes', name: '笔记工作台'},
  {id: 'docs', name: '开发者文档'},
];

type Example = Pick<TaskDetailData, 'id' | 'goal' | 'action' | 'state' | 'elapsed'> &
  Partial<Omit<TaskDetailData, 'project' | 'events'>> & {file: string; events?: TaskEvent[]};

const searchEvents: TaskEvent[] = [
  {seq: 2, time: '10:12:08', actor: '本机用户', title: '批准在隔离工作区执行'},
  {seq: 3, time: '10:13:12', actor: 'Claude Code', title: '读取搜索入口，提交首轮修改', evidence: {
    id: 'read', title: '工具调用与结果', kind:'text', source:'Claude Code · 第 1 轮 · read',
    text:'read("src/search.py")\n\ndef normalize(query):\n    return query.lower()\n',
  }},
  {seq: 4, time: '10:14:36', actor: 'Codex', title: '要求返工 · 补充空白输入处理', evidence:{
    id:'review', title:'审查意见', kind:'text', source:'Codex · 第 1 轮审查',
    text:'输入只有空格时，当前实现仍会向索引发起查询。请先去除首尾空白，保留关键词之间的空格。修改后重新验证。',
  }},
  {seq: 5, time: '10:17:02', actor: 'Claude Code', title: '同会话返工 · 修改 1 个文件', evidence:{
    id:'diff', title:'查看代码差异', kind:'diff', source:'src/search.py · 第 2 轮 · 工作区差异',
    text:'diff --git a/src/search.py b/src/search.py\n@@ -1,2 +1,2 @@\n def normalize(query):\n-    return query.lower()\n+    return query.strip().lower()',
  }},
  {seq: 6, time: '10:17:21', actor: 'Memory Hub', title: '语法检查通过，等待主 Agent 复审', evidence:{
    id:'test', title:'验证记录', kind:'test', source:'本机隔离检查 · 第 2 轮',
    text:'python -I -S -m py_compile src/search.py\nexit 0\n\n此检查仅验证 Python 语法。空白输入的行为仍需审查。',
  }},
];

const examples: Example[] = [
  {id:'128', goal:'修复归档对话的来源定位', file:'src/archive.py', state:'proposed', action:'等待你授权', elapsed:'等待 4 分钟',
    acceptance:'从已归档的消息跳转时应定位到原始会话，来源文件缺失时给出明确提示。'},
  {id:'124', goal:'核对同步冲突处理', file:'src/sync.py', state:'active', wait:'patch_confirmation',
    action:'原文件有改动，需核对补丁', elapsed:'12 分 08 秒', lead:'Cursor', review:'approved',
    events:[{seq:2,time:'10:16:39',actor:'Memory Hub',title:'检测到本机编辑，已保留原文件',evidence:{
      id:'patch',kind:'diff',title:'查看补丁',source:'changes.patch · 仅供核对',
      text:'--- a/src/sync.py\n+++ b/src/sync.py\n@@ -1 +1 @@\n-retry = True\n+retry = not conflict'}}]},
  {id:'127', goal:'整理项目路径匹配逻辑', file:'src/paths.py', state:'authorized', action:'等待工作区释放', elapsed:'等待 2 分钟'},
  {id:'126', goal:'补充增量采集的边界检查', file:'src/collector.py', state:'active', execution:'running', action:'正在读取采集记录', elapsed:'3 分 42 秒'},
  {id:'122', goal:'修正重复消息的去重规则', file:'src/ingestion.py', state:'active', execution:'rework', action:'正在核对事件顺序', elapsed:'8 分 16 秒', reworks:1, lead:'Cursor'},
  {id:'125', goal:'优化搜索词的空白处理', file:'src/search.py', state:'active', execution:'finished', review:'pending', reworks:1,
    action:'等待 Codex 复审', elapsed:'5 分 21 秒', events:searchEvents, acceptance:'去除首尾空白并转为小写，保留词间空格。'},
  {id:'121', goal:'修复会话标题回退逻辑', file:'src/title.py', state:'active', review:'approved', action:'已整合，待主端确认', elapsed:'6 分 10 秒'},
  {id:'120', goal:'统一导出文件的命名', file:'src/export.py', state:'completed', action:'已验证并确认', elapsed:'4 分 17 秒'},
  {id:'119', goal:'补全消息来源字段', file:'src/messages.py', state:'completed', action:'已验证并确认', elapsed:'9 分 02 秒', lead:'Cursor', reworks:1},
  {id:'118', goal:'检查长路径下的笔记导入', file:'src/importer.py', projectId:'notes', state:'active', execution:'running', action:'正在验证导入规则', elapsed:'1 分 25 秒'},
  {id:'117', goal:'核对接口示例与参数定义', file:'examples/api.py', projectId:'docs', state:'authorized', action:'等待执行', elapsed:'等待 1 分钟'},
  {id:'115', goal:'检查索引重建流程', file:'src/index.py', state:'failed', action:'执行超时', elapsed:'30 分钟'},
  {id:'114', goal:'整理旧版配置迁移', file:'src/config.py', state:'cancelled', action:'用户已取消', elapsed:'2 分钟'},
  {id:'108', goal:'优化大文件读取', file:'src/reader.py', state:'completed', action:'已验证并确认', elapsed:'11 分钟', recent:false},
];

export const previewTasks: TaskDetailData[] = examples.map(({file, events, ...item}) => {
  const project = projects.find(p => p.id === (item.projectId ?? 'hub'))!;
  const lead = item.lead ?? 'Codex';
  return {
    projectId:project.id, project:project.name, lead, worker:'Claude Code', reworks:0, recent:true,
    summary: '[交互示例] ' + project.name + ' · #' + item.id + ' · ' + item.goal + ' · ' + item.action,
    revision:1, acceptance:'只修改授权文件，保留现有接口并通过语法检查。',
    paths:[file], checks:['python -I -S -m py_compile ' + file], ...item,
    events:[
      {seq:1, time:'10:12:00', actor:lead, title:'提交需求 · ' + item.goal, evidence:{
        id:'handoff', title:'交接原文', source:lead + ' · 需求 v1', kind:'text',
        text:item.goal + '\n\n' + (item.acceptance ?? '保留现有接口并通过语法检查。') + '\n\n范围：' + file,
      }},
      ...(events ?? (item.state === 'proposed' ? [] : [{seq:2, time:'10:15:00', actor:'Memory Hub', title:item.action}])),
    ],
  };
});
