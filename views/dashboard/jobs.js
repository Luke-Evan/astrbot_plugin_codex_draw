const $ = id => document.getElementById(id);
const labels = {queued:"排队中", running:"生成中", reviewing:"检查成图", sending:"发送中",
  done:"已完成", failed:"失败", interrupted:"已中断", cancelled:"已取消"};
const kinds = {create:"创作", edit:"改图", redo:"重画"};
const displayTime = time => new Date(time * 1000).toLocaleString("zh-CN", {hour12:false});
const el = (tag, text, cls="") => {
  const node = document.createElement(tag);
  node.className = cls;
  node.textContent = text;
  return node;
};
function duration(job) {
  if (!job.started && job.ended) return "未执行";
  const secs = Math.max(0,Math.floor((job.ended || Date.now()/1000) - (job.started || job.created)));
  return (job.started ? "用时 " : "已等待 ") + (secs >= 60 ? Math.floor(secs/60)+" 分 " : "") + secs%60+" 秒";
}
function button(title, fn, danger=false) {
  const b=el("button",title,danger ? "small danger-text":"small");
  b.type="button";
  b.addEventListener("click",fn);
  return b;
}

export function initJobs(bridge) {
  let page=1, timer, loading=0, paused=false, busy=false, confirmAction, previewVersion=0;
  const panel=$("jobs"), modal=$("job-details"), confirm=$("job-confirm");
  const sync=$("job-sync");
  const trouble=error => {
    sync.classList.add("danger-text");
    sync.textContent=error.message || "任务请求失败，请稍后重试。";
  };
  function details(job) {
    const version=++previewVersion;
    $("job-title").textContent="任务 #"+job.id+" · "+labels[job.state];
    const body=$("job-detail-body");
    body.replaceChildren();
    const fields=[["发起人",job.nickname || "未命名"],["来源",job.group ? "群 "+job.group : "私聊"],
      ["提交时间",displayTime(job.created)],["生成设置",[job.backend==="api"?"API":"订阅",job.model||"默认模型",job.ratio||"自动比例"].join(" · ")],
      ["用户原话",job.original],["绘图提示词",job.prompt],["回图配文",job.caption],["备注",job.error]];
    for (const [name,value] of fields) {
      if (value) body.append(el("strong",name),el("p",value));
    }
    function preview(kind,title,available) {
      if (!available) return;
      const holder=el("div","","job-image");
      const load=button("查看"+title,async()=>{
        load.disabled=true;
        try {
          const response=kind==="result" && job.gallery && !job.output_available
            ? await bridge.apiGet("dashboard/gallery-preview",{id:job.gallery})
            : await bridge.apiGet("dashboard/job-preview",{id:job.id,kind});
          if (!response.image) throw new Error("图片已过期或不支持预览");
          if (version!==previewVersion) return;
          const img=el("img","");
          img.alt=title;
          img.src="data:image/webp;base64,"+response.image;
          holder.replaceChildren(img);
        } catch(error) { holder.textContent=error.message || "预览已过期"; }
      });
      holder.append(load);
      body.append(holder);
    }
    preview("reference","参考图",job.ref_available);
    preview("result","生成图",job.output_available || job.gallery);
    modal.showModal();
  }
  function row(job) {
    const item=el("article","","job-row");
    const info=el("div","","job-info");
    const title=el("div","","job-meta");
    title.append(el("span","#"+job.id),el("strong",job.nickname || "未命名"),
      el("span",job.group ? "群 "+job.group : "私聊"),el("span",kinds[job.action]||"绘图"));
    const text=el("p",job.original,"job-text");
    text.title=job.original;
    info.append(title,text);
    const time=el("div","","job-time");
    time.append(el("strong",labels[job.state],"state-"+job.state),el("span",duration(job)));
    const actions=el("div","","job-actions");
    actions.append(button("详情",()=>details(job)));
    if (job.state==="queued") actions.append(button("置顶",()=>run("first",job.id)));
    if (["queued","running","reviewing"].includes(job.state)) {
      actions.append(button(job.state==="queued"?"取消":"停止",()=>ask("cancel",job.id,
        "确认停止任务 #"+job.id+"？已产生的用量可能无法退回。"),true));
    } else if (["failed","interrupted"].includes(job.state)) {
      const retry=button("重试",()=>ask("retry",job.id,"确认重新生成 #"+job.id+" 并发到原会话？这会再次计入用量。"));
      retry.disabled=job.has_ref && !job.ref_available;
      if (retry.disabled) retry.title="参考图已过期";
      actions.append(retry);
    }
    item.append(info,time,actions);
    return item;
  }
  function render(data) {
    page=data.page;
    paused=data.paused;
    $("job-state").textContent=paused?"已暂停":"运行中";
    $("jobs-toggle").textContent=paused?"恢复队列":"暂停队列";
    const pending=data.jobs.filter(j=>j.state==="queued");
    const running=data.jobs.filter(j=>!j.ended && j.state!=="queued");
    const history=data.jobs.filter(j=>j.ended);
    $("jobs-clear").disabled=!pending.length;
    $("jobs-stop").disabled=!pending.length && !running.length;
    $("job-prev").disabled=page===1;
    $("job-next").disabled=page>=data.pages;
    $("job-page").textContent=page+" / "+data.pages+" 页";
    const metrics=[["进行中",running.length],["等待中",pending.length],["今日完成",data.stats.done||0],["今日失败",data.stats.failed||0]];
    $("job-stats").replaceChildren(...metrics.map(([label,value])=>{
      const cell=el("div","");
      cell.append(el("span",label),el("strong",value));
      return cell;
    }));
    for (const [id,items,empty] of [["job-running",running,"当前没有正在生成的图片"],["job-waiting",pending,"暂无排队任务"],["job-history",history,"尚无历史任务"]]) {
      const list=$(id);
      list.replaceChildren(...(items.length ? items.map(job=>{
        const r=row(job);
        r.dataset.id=job.id;
        r.dataset.state=job.state;
        return r;
      }):[el("p",empty,"job-empty")]));
    }
    sync.classList.remove("danger-text");
    sync.textContent="自动刷新 · "+new Date().toLocaleTimeString("zh-CN",{hour12:false});
  }
  async function refresh() {
    clearTimeout(timer);
    if (panel.hidden || busy) return;
    const seq=++loading;
    try {
      if (!document.hidden) {
        const data=await bridge.apiGet("dashboard/jobs",{page});
        if (seq===loading) render(data);
      }
    } catch(error) { if (seq===loading) trouble(error); }
    finally { if (seq===loading && !panel.hidden) timer=setTimeout(refresh,3000); }
  }
  async function run(action,id,confirmed=false) {
    if (busy) return;
    busy=true;
    loading++;
    clearTimeout(timer);
    try {
      await bridge.apiPost("dashboard/job-action",{action,id,confirm:confirmed});
      busy=false;
      await refresh();
    } catch(error) {
      busy=false;
      trouble(error);
      timer=setTimeout(refresh,6000);
    }
  }
  function ask(action,id,message) {
    confirmAction=()=>run(action,id,true);
    $("job-warning").textContent=message;
    confirm.showModal();
  }
  $("job-close").onclick=()=>modal.close();
  modal.addEventListener("close",()=>{ previewVersion++; $("job-detail-body").replaceChildren(); });
  $("job-back").onclick=()=>confirm.close();
  $("job-proceed").onclick=()=>{ confirm.close(); void confirmAction(); };
  $("jobs-refresh").onclick=refresh;
  $("jobs-toggle").onclick=()=>run(paused?"resume":"pause");
  $("jobs-clear").onclick=()=>ask("clear",null,"清空所有等待任务？正在生成的图片会继续。");
  $("jobs-stop").onclick=()=>ask("stop_all",null,"确认暂停队列，停止所有尚未发送的任务并清空等待队列？已开始发送的图片无法撤回。");
  $("job-prev").onclick=()=>{page--;void refresh();};
  $("job-next").onclick=()=>{page++;void refresh();};
  function show(on) {
    panel.hidden=!on;
    $("open-jobs").setAttribute("aria-pressed",String(on));
    if (on) {
      $("workspace").hidden=true;
      $("open-workspace").setAttribute("aria-pressed","false");
      void refresh();
    } else {
      loading++;
      clearTimeout(timer);
    }
  }
  $("open-jobs").disabled=false;
  $("open-jobs").addEventListener("click",()=>show(true));
  $("open-gallery").addEventListener("click",()=>show(false));
  $("open-workspace").addEventListener("click",()=>show(false));
  window.addEventListener("pagehide",()=>clearTimeout(timer));
}
