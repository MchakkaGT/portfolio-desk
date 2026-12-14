'use strict';
const icons={overview:'<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',research:'<circle cx="10" cy="10" r="6"/><path d="m15 15 5 5"/>',trades:'<path d="M3 17l5-5 4 3 8-9m-5 0h5v5"/>',journal:'<rect x="5" y="3" width="14" height="18" rx="2"/><path d="M9 8h6m-6 4h6m-6 4h4"/>',refresh:'<path d="M20 7v5h-5M4 17v-5h5M5.2 7a8 8 0 0 1 13-1L20 9M4 15l1.8 3a8 8 0 0 0 13-1"/>'};
const svg=name=>`<svg viewBox="0 0 24 24" aria-hidden="true">${icons[name]}</svg>`;
document.querySelectorAll('[data-icon]').forEach(el=>{el.innerHTML=svg(el.dataset.icon);});
const $=id=>document.getElementById(id), main=$('main'), dialog=$('dialog'), modal=$('dialog-content');
const labels={overview:'Overview',research:'Research',trades:'Trade review',journal:'Decision journal',practice:'Paper lab'};
const prompts={overview:'Review my portfolio and decision journal. What is going right, where am I taking too much risk, and what should I review next?',research:'Review the latest research briefs in Portfolio Desk. What evidence supports each thesis, what weakens it, and what would change your view?',trades:'Review my recent closed trades. What drove gains or losses, and what should we investigate about entries, exits, and sizing?',journal:'Review my decision journal and process scorecard. Which decisions are due, and what patterns are starting to emerge?',practice:'Review the paper lab. Compare the original research with forward outcomes and identify what the sample can and cannot support.'};
let data=null, failure='', researchKind='all', researchView='all', query='', selectedBrief=null, toastTimer, refreshing=false;
const researchWrites=new Set();
const escape=s=>String(s??'').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
const num=x=>x===null||x===undefined||x===''?null:Number(x);
const usd=(x,{signed=false, digits=2}={})=>{const n=num(x);if(!Number.isFinite(n))return '—';return `${signed&&n>0?'+':''}${new Intl.NumberFormat('en-US',{style:'currency',currency:'USD',maximumFractionDigits:digits,minimumFractionDigits:digits}).format(n)}`;};
const sign=x=>num(x)>0?'up':num(x)<0?'down':'';
const date=x=>{if(!x)return '—';const d=new Date(x.length===10?`${x}T12:00:00-05:00`:x);return Number.isNaN(+d)?'—':new Intl.DateTimeFormat('en-US',{month:'short',day:'numeric',year:'numeric',timeZone:'America/New_York'}).format(d);};
const latest=()=>data?.snapshots?.[0];
const currentPage=()=>Object.hasOwn(labels,location.hash.slice(1))?location.hash.slice(1):'overview';
const heading=(title,description,right='')=>`<div class="page-heading"><div><h1>${title}</h1><p>${description}</p></div>${right}</div>`;
const panel=(title,description,body,extra='')=>`<section class="panel"><div class="panel-head"><div><h2>${title}</h2><p>${description}</p></div>${extra}</div>${body}</section>`;
const empty=message=>`<p class="empty">${message}</p>`;
const tag=(text,klass='')=>`<span class="tag ${escape(klass)}">${escape(text)}</span>`;
const roleName={primary:'Primary source',independent:'Independent analysis',community:'Community discussion'};
const kindName={article:'Article',news:'News',earnings:'Earnings',digest:'Digest',thesis:'Thesis'};
const table=(headers,rows)=>`<div class="table-wrap"><table><thead><tr>${headers.map(([title,number])=>`<th scope="col"${number?' class="number"':''}>${title}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
const cell=(content,klass='')=>`<td${klass?` class="${klass}"`:''}>${content}</td>`;
const metric=(label,value,note,klass='')=>`<div class="metric ${klass}"><div class="metric-label">${label}</div><div class="metric-value">${value}</div><small>${note}</small></div>`;
function cashNote(snapshot){
  const d=data.cash_detail, same=d&&num(d.cash)===num(snapshot.cash)&&num(d.buying_power)===num(snapshot.buying_power);
  const orders=same&&d.matches_gap?d.open_buy_limits:[];
  const description=orders.length===1?`${usd(d.difference)} matches open ${escape(orders[0].symbol)} buy`:
    orders.length?`${usd(d.difference)} matches open buys`:null;
  return `Buying power ${usd(snapshot.buying_power)}${description?`<br>${description}`:''}`;
}
function notice(message){$('toast').textContent=message;$('toast').hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>{$('toast').hidden=true;},4300);}
const chartOptions={account:{days:0},paper:{days:0,mode:'equity'}};
const chartModels=new Map();
const chartDateTime=new Intl.DateTimeFormat('en-US',{month:'short',day:'numeric',year:'numeric',hour:'numeric',minute:'2-digit',timeZone:'America/New_York',timeZoneName:'short'});
const chartDay=new Intl.DateTimeFormat('en-US',{month:'short',day:'numeric',timeZone:'America/New_York'});
const chartClock=new Intl.DateTimeFormat('en-US',{hour:'numeric',minute:'2-digit',timeZone:'America/New_York'});
const chartPercent=(n,digits=2)=>`${n>0?'+':''}${n.toFixed(digits)}%`;
const chartPoints=(rows,timestamp,value)=>rows.map(row=>({time:Date.parse(timestamp(row)),value:num(value(row)),spy:num(row.benchmark_price)}))
  .filter(point=>Number.isFinite(point.time)&&Number.isFinite(point.value)).sort((a,b)=>a.time-b.time);
function curve(){
  const account=latest()?.account_last4;
  const rows=(data.snapshots??[]).filter(row=>!account||row.account_last4===account);
  return historyChart('account',chartPoints(rows,row=>row.captured_at,row=>row.snapshot?.account_value),
    'Account balance','Refresh Robinhood to save your first snapshot.');
}
function chartBounds(values,comparison){
  let minimum=Infinity,maximum=-Infinity;
  for(const value of values){minimum=Math.min(minimum,value);maximum=Math.max(maximum,value);}
  const spread=maximum-minimum;
  const padded=spread ? Math.max(spread*.08,comparison ? .005 : .02) : Math.max(Math.abs(minimum)*.01,.5);
  const target=(spread+2*padded)/4;
  const magnitude=10**Math.floor(Math.log10(target));
  const step=([1,2,2.5,5,10].find(factor=>factor*magnitude>=target)??10)*magnitude;
  const low=Math.floor((minimum-padded)/step)*step, high=Math.ceil((maximum+padded)/step)*step;
  const ticks=Array.from({length:Math.round((high-low)/step)+1},(_,i)=>low+i*step).reverse();
  return {low,high,step,ticks};
}
function chartAxisValue(value,step,comparison){
  const digits=Math.min(3,step.toFixed(8).split('.')[1].replace(/0+$/,'').length);
  if(comparison)return `${value.toFixed(digits)}%`;
  if(Math.abs(value)>=1000&&step>=100){
    return new Intl.NumberFormat('en-US',{style:'currency',currency:'USD',notation:'compact',maximumFractionDigits:2}).format(value);
  }
  return usd(value,{digits});
}
function historyChart(id,allPoints,label,noData){
  if(!allPoints.length)return empty(noData);
  const options=chartOptions[id], isPaper=id==='paper';
  const cutoff=allPoints.at(-1).time-options.days*24*60*60*1000;
  const selected=allPoints.filter(point=>!options.days||point.time>=cutoff);
  const matched=selected.filter(point=>point.spy>0&&Number.isFinite(point.spy)&&point.value>=0);
  const base=matched.findIndex(point=>point.value>0);
  const paired=base<0?[]:matched.slice(base);
  const compare=options.mode==='comparison';
  const points=compare&&paired.length ? paired.map(point=>({...point,
    primary:(point.value/paired[0].value-1)*100,secondary:(point.spy/paired[0].spy-1)*100})) :
    compare?[]:selected.map(point=>({...point,primary:point.value}));
  const selectedIndex=Math.max(0,points.length-1);
  const controls=`<div class="history-chart-options"><label>Range <select data-chart-range="${id}"><option value="0"${options.days===0?' selected':''}>All snapshots</option><option value="7"${options.days===7?' selected':''}>Last 7 days</option><option value="30"${options.days===30?' selected':''}>Last 30 days</option></select></label>${isPaper?`<label>Show <select data-chart-mode="${id}"><option value="equity"${!compare?' selected':''}>Paper equity</option><option value="comparison"${compare?' selected':''}>Return vs. SPY</option></select></label>`:''}</div>`;
  if(!points.length)return `<figure class="history-chart" data-history-chart="${id}">${controls}${empty('No matched Paper Lab and SPY snapshots in this range.')}</figure>`;
  const values=points.flatMap(point=>compare?[point.primary,point.secondary]:[point.primary]);
  const {low,high,step,ticks}=chartBounds(values,compare);
  const first=points[0].time,last=points.at(-1).time,timeSpan=last-first;
  const x=time=>timeSpan ? 2+(time-first)/timeSpan*96 : 50;
  const y=value=>(high-value)/(high-low)*100;
  const timeFormat=timeSpan<24*60*60*1000&&chartDay.format(first)===chartDay.format(last)?chartClock:chartDay;
  const xLabels=timeSpan?[first,last]:[first];
  const getLine=field=>points.map(point=>`${x(point.time)*6},${y(point[field])*1.6}`).join(' ');
  const model={points,x,y,compare,label,selectedIndex};
  chartModels.set(id,model);
  return `<figure class="history-chart" data-history-chart="${id}" aria-label="${label} over time">
    ${controls}
    <div class="history-chart-readout" data-chart-readout>${chartReadout(model)}</div>
    ${compare?'<div class="history-chart-legend"><span><i></i> Paper Lab</span><span><i></i> SPY price</span></div>':''}
    <div class="history-chart-axes" aria-hidden="true">
      <div class="history-chart-y">${ticks.map(value=>`<span style="top:${y(value)}%">${chartAxisValue(value,step,compare)}</span>`).join('')}</div>
      <div class="history-chart-plot" data-chart-plot>
        <svg viewBox="0 0 600 160" preserveAspectRatio="none" aria-hidden="true">
          ${ticks.map(value=>`<line class="history-grid-line" x1="0" y1="${y(value)*1.6}" x2="600" y2="${y(value)*1.6}" vector-effect="non-scaling-stroke"/>`).join('')}
          ${compare&&low<0&&high>0?`<line class="history-zero-line" x1="0" y1="${y(0)*1.6}" x2="600" y2="${y(0)*1.6}" vector-effect="non-scaling-stroke"/>`:''}
          ${points.length>1?`<polyline class="history-primary-line" points="${getLine('primary')}" vector-effect="non-scaling-stroke"/>`:''}
          ${compare&&points.length>1?`<polyline class="history-spy-line" points="${getLine('secondary')}" vector-effect="non-scaling-stroke"/>`:''}
        </svg>
        <span class="history-chart-cursor" data-chart-cursor style="left:${x(last)}%"></span>
        ${points.length<=24?points.map(point=>`<span class="history-chart-sample" style="left:${x(point.time)}%;top:${y(point.primary)}%"></span>`).join(''):''}
        <span class="history-chart-dot" data-chart-dot style="left:${x(last)}%;top:${y(points.at(-1).primary)}%"></span>
        ${compare?`<span class="history-chart-dot spy" data-spy-dot style="left:${x(last)}%;top:${y(points.at(-1).secondary)}%"></span>`:''}
      </div>
      <div class="history-chart-x ${timeSpan?'':'one-time'}">${xLabels.map(time=>`<span>${timeFormat.format(time)}</span>`).join('')}</div>
    </div>
    ${points.length>1?`<label class="history-chart-inspect"><span>Inspect saved snapshot</span><input data-chart-index type="range" min="0" max="${points.length-1}" value="${selectedIndex}" aria-valuetext="${escape(chartValueText(model))}"></label>`:''}
    <figcaption>${points.length} ${points.length===1?'saved snapshot':'saved snapshots'} · ${compare?'Both start at 0% on the first matched snapshot. SPY excludes dividends.':isPaper?'Virtual cash plus open positions valued from observed quotes.':'Saved balances in USD. Deposits and withdrawals affect this line.'}${points.length===1?' A second snapshot will show the change.':timeSpan?' Spacing follows elapsed time.':''}</figcaption>
  </figure>`;
}
function chartReadout(model){
  const point=model.points[model.selectedIndex], first=model.points[0];
  const change=point.value-first.value;
  return `<div><span>${model.compare?'Paper return':model.label}</span><strong>${model.compare?chartPercent(point.primary):usd(point.value)}</strong></div>`+
    (model.compare?`<div class="history-chart-spy-value"><span>SPY price return</span><strong>${chartPercent(point.secondary)}</strong></div>`:
      `<div><span>Change in selected range</span><strong class="${sign(change)}">${usd(change,{signed:true})}</strong></div>`)+
    `<time datetime="${new Date(point.time).toISOString()}">${chartDateTime.format(point.time)}</time>`;
}
function chartValueText(model){
  const point=model.points[model.selectedIndex];
  return `${chartDateTime.format(point.time)}, ${model.compare?`Paper ${chartPercent(point.primary)}, SPY ${chartPercent(point.secondary)}`:usd(point.value)}`;
}
function selectChartPoint(chart,index){
  const model=chartModels.get(chart.dataset.historyChart);
  if(!model?.points[index]||model.selectedIndex===index)return;
  model.selectedIndex=index;
  const point=model.points[index], left=`${model.x(point.time)}%`;
  chart.querySelector('[data-chart-readout]').innerHTML=chartReadout(model);
  chart.querySelector('[data-chart-cursor]').style.left=left;
  const dot=chart.querySelector('[data-chart-dot]');
  dot.style.left=left;dot.style.top=`${model.y(point.primary)}%`;
  const spy=chart.querySelector('[data-spy-dot]');
  if(spy){spy.style.left=left;spy.style.top=`${model.y(point.secondary)}%`;}
  const slider=chart.querySelector('[data-chart-index]');
  if(slider){slider.value=index;slider.setAttribute('aria-valuetext',chartValueText(model));}
}
function seekChart(event){
  const plot=event.target.closest('[data-chart-plot]');
  if(!plot)return;
  const chart=plot.closest('[data-history-chart]'), model=chartModels.get(chart.dataset.historyChart);
  if(!model?.points.length)return;
  const bounds=plot.getBoundingClientRect();
  const position=(event.clientX-bounds.left)/bounds.width*100;
  let nearest=0,distance=Infinity;
  model.points.forEach((point,index)=>{const gap=Math.abs(model.x(point.time)-position);if(gap<=distance){nearest=index;distance=gap;}});
  selectChartPoint(chart,nearest);
}
document.addEventListener('pointermove',event=>{if(event.pointerType==='mouse'||event.pointerType==='pen')seekChart(event);});
document.addEventListener('click',seekChart);
document.addEventListener('input',event=>{
  if(event.target.matches('[data-chart-index]'))selectChartPoint(event.target.closest('[data-history-chart]'),Number(event.target.value));
});
document.addEventListener('change',event=>{
  const {chartRange,chartMode}=event.target.dataset;
  const id=chartRange??chartMode;
  if(!id)return;
  if(chartRange)chartOptions[id].days=Number(event.target.value);
  else chartOptions[id].mode=event.target.value;
  const control=chartRange?'data-chart-range':'data-chart-mode';
  const chart=event.target.closest('[data-history-chart]');
  chart.outerHTML=id==='account'?curve():paperCurve(data.paper?.equity_history??[]);
  document.querySelector(`[${control}="${id}"]`)?.focus();
});
function holdings(rows){return rows.length?table([['Symbol'],['Shares',1],['Weight',1],['Market value',1],['Open P&L',1]],rows.map(p=>`<tr>${cell(escape(p.symbol),'symbol')}${cell(escape(p.quantity??'—'),'number')}${cell(Number.isFinite(num(p.estimated_account_weight_pct))?`${Number(p.estimated_account_weight_pct).toFixed(1)}%`:'—','number')}${cell(usd(p.market_value),'number')}${cell(usd(p.unrealized_pnl,{signed:true}),`number ${sign(p.unrealized_pnl)}`)}</tr>`)):empty('No stock positions in the latest snapshot.');}
const holdingsView={query:'',performance:'all',sort:'market_value',direction:'desc'};
const holdingNumber=new Intl.NumberFormat('en-US',{maximumFractionDigits:8});
const holdingQuoteTime=new Intl.DateTimeFormat('en-US',{month:'short',day:'numeric',hour:'numeric',minute:'2-digit',timeZone:'America/New_York',timeZoneName:'short'});
const holdingPct=(value,{signed=false,digits=2}={})=>Number.isFinite(num(value))?`${signed&&num(value)>0?'+':''}${num(value).toFixed(digits)}%`:'—';
const missingSortValue=value=>typeof value!=='string'&&!Number.isFinite(value);
function lastPrice(row){
  const timestamp=Date.parse(row.last_price_at);
  return Number.isFinite(timestamp)?`<span title="Last reported trade · ${escape(holdingQuoteTime.format(timestamp))}">${usd(row.last_price)}</span>`:usd(row.last_price);
}
function totalReturnPct(row){
  if(Number.isFinite(num(row.unrealized_pnl_pct)))return num(row.unrealized_pnl_pct);
  const qty=num(row.quantity), cost=num(row.average_cost_per_share), pnl=num(row.unrealized_pnl);
  return Number.isFinite(qty)&&qty!==0&&cost>0&&Number.isFinite(pnl)?pnl/(Math.abs(qty)*cost)*100:null;
}
const holdingColumns=[
  ['symbol','Symbol',r=>r.symbol,r=>escape(r.symbol)],
  ['quantity','Shares',r=>num(r.quantity),r=>Number.isFinite(num(r.quantity))?holdingNumber.format(num(r.quantity)):'—'],
  ['last_price','Last price',r=>num(r.last_price),lastPrice],
  ['last_price_change_pct','Percent change',r=>num(r.last_price_change_pct),r=>holdingPct(r.last_price_change_pct,{signed:true}),true],
  ['average_cost_per_share','Average cost',r=>num(r.average_cost_per_share),r=>usd(r.average_cost_per_share)],
  ['market_value','Your equity',r=>num(r.market_value),r=>usd(r.market_value)],
  ['estimated_account_weight_pct','Weight',r=>num(r.estimated_account_weight_pct),r=>holdingPct(r.estimated_account_weight_pct,{digits:1})],
  ['day_pnl_estimate','Today’s return',r=>num(r.day_pnl_estimate),r=>usd(r.day_pnl_estimate,{signed:true}),true],
  ['unrealized_pnl','Total return',r=>num(r.unrealized_pnl),r=>usd(r.unrealized_pnl,{signed:true}),true],
  ['unrealized_pnl_pct','Total percent change',totalReturnPct,r=>holdingPct(totalReturnPct(r),{signed:true}),true],
];
const holdingSortOptions=[['symbol','Symbol'],['last_price','Last price'],['last_price_change_pct','Percent change'],['market_value','Your equity'],['day_pnl_estimate','Today’s return'],['unrealized_pnl','Total return'],['unrealized_pnl_pct','Total percent change'],['estimated_account_weight_pct','Weight'],['quantity','Shares'],['average_cost_per_share','Average cost']];
function visibleHoldings(rows){
  const terms=holdingsView.query.trim().toUpperCase().split(/[\s,]+/).filter(Boolean);
  const [,,getValue]=holdingColumns.find(([id])=>id===holdingsView.sort);
  return rows.filter(row=>{
    if(terms.length&&!terms.some(term=>row.symbol.toUpperCase().includes(term)))return false;
    const pnl=num(row.unrealized_pnl);
    if(holdingsView.performance==='gain')return pnl>0;
    if(holdingsView.performance==='loss')return pnl<0;
    if(holdingsView.performance==='flat')return pnl===0;
    if(holdingsView.performance==='unknown')return !Number.isFinite(pnl);
    return true;
  }).sort((a,b)=>{
    const x=getValue(a),y=getValue(b);
    if(missingSortValue(x))return missingSortValue(y)?a.symbol.localeCompare(b.symbol):1;
    if(missingSortValue(y))return -1;
    const cmp=typeof x==='string'?x.localeCompare(y):x-y;
    return cmp*(holdingsView.direction==='asc'?1:-1)||a.symbol.localeCompare(b.symbol);
  });
}
function holdingRows(rows){
  return rows.map(row=>`<tr>${holdingColumns.map(([id,,value,format,color])=>cell(format(row),id==='symbol'?'symbol':`number${color?` ${sign(value(row))}`:''}`)).join('')}</tr>`).join('');
}
function updateHoldings(){
  const all=latest()?.snapshot?.equities?.positions??[];
  const rows=visibleHoldings(all);
  const body=$('holding-rows');
  if(!body)return;
  body.innerHTML=rows.length?holdingRows(rows):`<tr><td colspan="${holdingColumns.length}" class="muted">${all.length?'No holdings match the filters.':'No stock or ETF positions in the latest snapshot.'}</td></tr>`;
  $('holding-count').textContent=`${rows.length} of ${all.length} holdings`;
  $('holding-sort').value=holdingsView.sort;
  $('holding-direction').textContent=holdingsView.direction==='asc'?'Ascending ↑':'Descending ↓';
  document.querySelectorAll('[data-holding-column]').forEach(th=>{
    const active=th.dataset.holdingColumn===holdingsView.sort;
    if(active)th.setAttribute('aria-sort',holdingsView.direction==='asc'?'ascending':'descending');else th.removeAttribute('aria-sort');
    th.querySelector('.sort-indicator').textContent=active?(holdingsView.direction==='asc'?'↑':'↓'):'';
  });
}
function allHoldings(s){
  const description=s.equities?.close_date?`Your equity and total return use the ${date(s.equities.close_date)} close.`:'Your equity and total return use the last saved close.';
  const filterOptions=[['all','All returns'],['gain','Gains'],['loss','Losses'],['flat','Breakeven'],['unknown','Unavailable']];
  return panel('All holdings',description,`<div class="holdings-controls"><label>Search symbols<input id="holding-query" type="search" placeholder="e.g. NVDA, WDC" value="${escape(holdingsView.query)}"></label><label>Performance<select id="holding-performance">${filterOptions.map(([key,label])=>`<option value="${key}"${key===holdingsView.performance?' selected':''}>${label}</option>`).join('')}</select></label><label>Sort by<select id="holding-sort">${holdingSortOptions.map(([key,label])=>`<option value="${key}">${label}</option>`).join('')}</select></label><button type="button" class="btn" id="holding-direction"></button><span class="meta holdings-count" id="holding-count" role="status"></span></div><div class="table-wrap holdings-table" tabindex="0" role="region" aria-label="Sortable stocks and ETFs"><table><thead><tr>${holdingColumns.map(([id,label])=>`<th scope="col" data-holding-column="${id}"${id==='symbol'?'':' class="number"'}><button type="button" data-holding-sort="${id}">${label}<span class="sort-indicator" aria-hidden="true"></span></button></th>`).join('')}</tr></thead><tbody id="holding-rows"></tbody></table></div><p class="meta holdings-note">Last price and percent change use the most recent trade at refresh and may include extended hours. Today’s return is estimated versus the adjusted prior close when the share count has not changed. Refresh to load fields missing from older snapshots.</p>`);
}
function compactBrief(row){return `<button type="button" class="research-item" data-brief="${escape(row.id)}">${tag(kindName[row.kind]??row.kind,row.kind)} ${tag(row.ticker??date(row.date))}<strong>${escape(row.title)}</strong><p>${escape(row.summary.length>145?`${row.summary.slice(0,145)}…`:row.summary)}</p></button>`;}
function overview(){
  const s=latest()?.snapshot??{}, recent=visibleResearch(), due=(data.decisions??[]).filter(d=>d.status==='due');
  const account=latest()?.account_last4;
  return heading('Portfolio overview','Account performance, recent research, and decisions that need attention.',account?`<span class="pill"><span class="dot"></span> Account ••••${escape(account)}</span>`:'')+
    `<div class="metrics">${metric('Account value',usd(s.account_value),latest()?`Captured ${date(latest().captured_at)}`:'Awaiting your first snapshot','lead')}${metric('Cash',usd(s.cash),cashNote(s))}${metric('Open equity P&L',`<span class="${sign(s.equities?.unrealized_pnl)}">${usd(s.equities?.unrealized_pnl,{signed:true})}</span>`,s.equities?.close_date?`Close · ${date(s.equities.close_date)}`:'Stocks and ETFs')}${metric('Realized P&L',`<span class="${sign(data.trades?.net_pnl)}">${usd(data.trades?.net_pnl,{signed:true})}</span>`,data.trades?'Rolling month · closed trades':'Refresh to load closed trades')}</div>`+
    `<div class="layout">${panel('Account value history','Saved balances. Deposits and withdrawals affect this line.',curve(),tag(`${data.snapshots?.length??0} saved`))}${panel('Research desk','News, earnings, and thesis notes.',recent.length?`<div class="research-list">${recent.slice(0,3).map(compactBrief).join('')}</div>`:empty('Research briefs will appear here when they’re saved from Codex.'),'<a class="text-btn" href="#research">All research →</a>')}</div>`+
    `<div class="stack">${allHoldings(s)}${panel('Decision check-in',`${due.length} due for review`,due.length?due.slice(0,3).map(d=>`<p><strong>${escape(d.symbol)}</strong> <span class="muted">${escape(d.action)} · ${date(d.review_on)}</span></p>`).join(''):empty('No decisions due. Record a trade idea or a decision to pass so you can review it later.'),'<a class="text-btn" href="#journal">Open journal →</a>')}</div>`;
}
function briefPreference(id){return data.research_preferences?.[id]??{starred:false,dismissed:false};}
function visibleResearch(){return (data.research??[]).filter(row=>!briefPreference(row.id).dismissed);}
function researchCard(r){
  const {starred,dismissed}=briefPreference(r.id);
  const id=escape(r.id), title=escape(r.title), disabled=researchWrites.has(String(r.id))?' disabled':'';
  const detail=typeof briefIdentity==='function'?briefIdentity(r):'';
  return `<article class="brief" data-research-card="${id}">
    <div class="brief-card-head"><div class="brief-tags">${tag(kindName[r.kind]??r.kind,r.kind)} ${r.ticker?tag(r.ticker):''} <span class="meta">${date(r.date)}</span></div>
    <div class="brief-controls">
      <button type="button" class="brief-action brief-star" data-research-pref="starred" aria-label="Star ${title}" aria-pressed="${starred}" title="${starred?'Remove star':'Star brief'}"${disabled}><span aria-hidden="true">${starred?'★':'☆'}</span></button>
      <button type="button" class="brief-action${dismissed?' brief-restore':''}" data-research-pref="dismissed" aria-label="${dismissed?'Restore':'Dismiss'} ${title}" title="${dismissed?'Restore brief':'Dismiss brief'}"${disabled}><span aria-hidden="true">${dismissed?'Restore':'×'}</span></button>
    </div></div>
    <h2>${title}</h2>${detail}<p>${escape(r.summary)}</p><button class="btn" type="button" data-brief="${id}">Read analysis →</button>
  </article>`;
}
function researchResults(){
  const q=query.toLowerCase().trim();
  const rows=(data.research??[]).filter(r=>{
    const {starred,dismissed}=briefPreference(r.id);
    const visible=researchView==='dismissed'?dismissed:!dismissed&&(researchView!=='starred'||starred);
    const search=[r.ticker,r.title,r.summary,r.decision_context?.company_name];
    return visible&&(researchKind==='all'||r.kind===researchKind)&&(!q||search.some(v=>String(v??'').toLowerCase().includes(q)));
  });
  const message=q||researchKind!=='all'?'No research matches these filters.':researchView==='starred'?'Star a brief to find it here.':researchView==='dismissed'?'No dismissed briefs.':'Saved research briefs will appear here.';
  return rows.length?`<div class="brief-grid">${rows.map(researchCard).join('')}</div>`:empty(message);
}
function research(){
  const views=[['all','All'],['starred','Starred'],['dismissed','Dismissed']];
  return heading('Research desk','Compare primary evidence, independent analysis, and community views before making a decision.')+
    `<div class="research-toolbar"><div class="research-views" role="group" aria-label="Research view">${views.map(([key,label])=>`<button type="button" data-research-view="${key}" aria-pressed="${researchView===key}">${label}</button>`).join('')}</div><div class="filters"><input id="research-query" aria-label="Search briefs" type="search" placeholder="Search ticker or topic" value="${escape(query)}"><select id="research-kind" aria-label="Filter by type"><option value="all">All types</option>${Object.entries(kindName).map(([k,v])=>`<option value="${k}"${k===researchKind?' selected':''}>${v}</option>`).join('')}</select></div></div><div id="research-results">${researchResults()}</div>`;
}
function tickerResearch(symbol){
  return symbol?visibleResearch().filter(row=>row.ticker?.toUpperCase()===symbol.toUpperCase()):[];
}
function tradeTicker(symbol, index){
  if(!symbol)return 'Unlabeled';
  const count=tickerResearch(symbol).length;
  return `<button type="button" class="trade-link" data-trade-symbol="${escape(symbol)}"${index===undefined?'':` data-trade-index="${index}"`} aria-label="Review ${escape(symbol)}${count?`, ${count} saved research ${count===1?'brief':'briefs'}`:''}">${escape(symbol)} <span aria-hidden="true">↗</span></button>`;
}
function openPositionRows(positions,{linked=true}={}){
  return positions.length?table([['Symbol'],['Shares',1],['Weight',1],['Market value',1],['Open P&L',1]],positions.map(p=>{
    const weight=num(p.estimated_account_weight_pct);
    const ticker=linked?tradeTicker(p.symbol):escape(p.symbol);
    return `<tr>${cell(ticker,'symbol')}${cell(escape(p.quantity??'—'),'number')}${cell(Number.isFinite(weight)?`${weight.toFixed(1)}%`:'—','number')}${cell(usd(p.market_value),'number')}${cell(usd(p.unrealized_pnl,{signed:true}),`number ${sign(p.unrealized_pnl)}`)}</tr>`;
  })):empty('No stock positions in the latest snapshot.');
}
function trades(){
  const t=data.trades, entries=t?.entries??[];
  const known=entries.map(x=>num(x.realized_gain)).filter(Number.isFinite);
  const gains=known.reduce((s,n)=>s+Math.max(0,n),0), losses=known.reduce((s,n)=>s+Math.min(0,n),0);
  const complete=known.length===entries.length;
  const p=latest()?.snapshot?.equities?.positions??[];
  const bySymbol=new Map();
  for(const trade of entries){const n=num(trade.realized_gain);if(!Number.isFinite(n))continue;const symbol=trade.symbol||'';const group=bySymbol.get(symbol)??{count:0,pnl:0};group.count++;group.pnl+=n;bySymbol.set(symbol,group);}
  const drivers=[...bySymbol].sort((a,b)=>Math.abs(b[1].pnl)-Math.abs(a[1].pnl)).slice(0,6);
  const orderedExits=entries.map((row,index)=>({row,index})).sort((a,b)=>(num(a.row.realized_gain)??Infinity)-(num(b.row.realized_gain)??Infinity));
  return heading('Trade review','Open a ticker to compare your trade or position with saved research and journal notes.')+
    `<div class="metrics">${metric('Net realized',usd(t?.net_pnl,{signed:true}),'Robinhood rolling month','lead')}${metric('Gross gains',`<span class="up">${usd(t&&complete?gains:null)}</span>`,'Profitable closing trades')}${metric('Gross losses',`<span class="down">${usd(t&&complete?losses:null)}</span>`,'Losing closing trades')}${metric('Closed trades',escape(t?.closing_trade_count??'—'),t?.as_of?`Captured ${date(t.as_of)}`:'Awaiting Robinhood refresh')}</div>`+
    `<div class="layout">${panel('Biggest realized drivers','Grouped by ticker and ranked by reported impact in the rolling month.',drivers.length?table([['Symbol'],['Exits',1],['Net P&L',1]],drivers.map(([s,g])=>`<tr>${cell(tradeTicker(s),'symbol')}${cell(g.count,'number')}${cell(usd(g.pnl,{signed:true}),`number ${sign(g.pnl)}`)}</tr>`)):empty('No realized drivers in this window.'))}${panel('What to check','The result tells you where to investigate.',`<ol class="review-checks"><li>Pull the original entry and exit fills.</li><li>Compare your size and timing with the plan you had then.</li><li>Check what news was available when you acted and what changed afterward.</li></ol>`)}</div>`+
    `<div class="stack">${panel('Recent closing trades','Sorted by realized loss first.',entries.length?table([['Date'],['Symbol'],['Side'],['Quantity',1],['Exit price',1],['Realized P&L',1]],orderedExits.map(({row:x,index})=>`<tr>${cell(date(x.timestamp))}${cell(tradeTicker(x.symbol,index),'symbol')}${cell(escape(x.side))}${cell(escape(x.quantity),'number')}${cell(usd(x.price),'number')}${cell(usd(x.realized_gain,{signed:true}),`number ${sign(x.realized_gain)}`)}</tr>`)):empty(t?'No closing trades in this window.':'Refresh Robinhood to load realized trade history.'))}${panel('Open positions','Stock and ETF gains and losses at the last saved close.',openPositionRows(p.slice().sort((a,b)=>(num(a.unrealized_pnl)??Infinity)-(num(b.unrealized_pnl)??Infinity))))}</div>`;
}

function reviewPrompt(symbol, exit){
  const context=exit?`the ${symbol} closing trade on ${date(exit.timestamp)}`:`my ${symbol} position and any recent closing trades`;
  return `Review ${context} using Portfolio Desk and the read-only Robinhood tools. Check the original entry and exit fills, position size and risk plan if recorded, and date the news against the decision. Compare primary disclosures, independent reporting and relevant public discussion. Separate what was knowable at the time from what came later. Tell me what we can verify, what is uncertain, and one process change worth testing. Save any sufficiently sourced new brief to Portfolio Desk.`;
}

function openTradeReview(symbol,index){
  selectedBrief=null;
  const exit=index===undefined?null:data.trades?.entries?.[Number(index)];
  const briefs=tickerResearch(symbol);
  const positions=(latest()?.snapshot?.equities?.positions??[]).filter(p=>p.symbol===symbol);
  const decisions=(data.decisions??[]).filter(d=>d.symbol===symbol);
  const exitDay=exit?.timestamp?new Intl.DateTimeFormat('en-CA',{timeZone:'America/New_York',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date(exit.timestamp)):null;
  const matchRows=briefs.map(r=>{
    const when=exitDay?(r.date>exitDay?'Analysis dated after the exit':r.date===exitDay?'Same day · timing unverified':'Analysis dated before the exit'):'';
    return `<div>${compactBrief(r)}${when?`<p class="meta trade-brief-date">${when} · ${date(r.date)}</p>`:`<p class="meta trade-brief-date">${date(r.date)}</p>`}</div>`;
  }).join('');
  openModal(`<div class="details-head"><div><h2 id="dialog-title">Review ${escape(symbol)}</h2><p class="meta">${exit?`Closing trade · ${date(exit.timestamp)}`:'Position and trade context'}</p></div><button class="btn" type="button" data-close>Close</button></div>
    ${exit?`<p>${escape(exit.side)} ${escape(exit.quantity)} at ${usd(exit.price)} · <strong class="${sign(exit.realized_gain)}">${usd(exit.realized_gain,{signed:true})} realized</strong></p>`:''}
    ${positions.length?`<h3>Current exposure</h3>${openPositionRows(positions,{linked:false})}`:''}
    <h3>Saved research</h3>${briefs.length?`<div class="research-list">${matchRows}</div>`:empty('No saved brief for this ticker yet. Ask Codex to investigate it and save a sourced brief.')}
    <h3>Decision journal</h3>${decisions.length?decisions.map(d=>`<article class="journal-item"><div class="details-head"><p><strong>${date(d.decided_on)} · ${escape(d.action)}</strong>${d.retrospective?' · retrospective':''}</p><button class="btn" type="button" data-review="${escape(d.id)}">Add review</button></div><p>${escape(d.thesis)}</p><p><strong>Reconsider if</strong> ${escape(d.invalidation)}</p>${d.risk_usd!=null?`<p class="meta">Planned risk ${usd(d.risk_usd)}</p>`:''}</article>`).join(''):empty('No recorded plan for this ticker.')}
    <p class="meta">Research provides context. A headline or a profit and loss figure alone cannot explain why a trade worked.</p><button class="btn primary" type="button" data-copy-trade="${escape(symbol)}"${exit?` data-trade-index="${Number(index)}"`:''}>Copy investigation prompt</button>`);
}
function journal(){
  const decisions=data.decisions??[], cohorts=Object.entries(data.scorecard?.monthly_cohorts??{}).reverse();
  return heading('Decision journal','Record the plan before you act. Review the process separately from the result.','<button class="btn primary" type="button" data-decision>+ Record decision</button>')+
    `<div class="stack">${panel('Process scorecard','Prospective decisions only. Early samples are useful for spotting habits.',cohorts.length?table([['Decision month'],['Decisions',1],['Risk budgets',1],['Due reviews done',1],['Plan followed',1]],cohorts.map(([month,c])=>`<tr>${cell(escape(month))}${cell(escape(c.prospective),'number')}${cell(`${escape(c.prospective_with_risk_budget)} / ${escape(c.prospective)}`,'number')}${cell(`${escape(c.due_prospective_reviews_completed)} / ${escape(c.due_prospective_reviews)}`,'number')}${cell(escape(c.prospective_process_assessments?.followed??0),'number')}</tr>`)):empty('The scorecard will populate after you record decisions. Include passes to track ideas you deliberately skipped.'))}${panel('Decisions','Thesis, what would change it, and the follow-up.',decisions.length?decisions.map(d=>`<article class="journal-item"><div class="details-head"><div>${tag(d.status)} ${d.retrospective?tag('Retrospective'):''}<h3>${escape(d.symbol)} · ${escape(d.action)}</h3></div><button class="btn" type="button" data-review="${escape(d.id)}">Add review</button></div><p>${escape(d.thesis)}</p><p><strong>Reconsider if</strong> ${escape(d.invalidation)}</p><p class="meta">Review ${date(d.review_on)}${d.risk_usd!=null?` · Planned risk ${usd(d.risk_usd)}`:''}</p>${(d.reviews??[]).map(r=>`<p class="meta">${date(r.observed_on)} · ${escape(r.notes)}${r.process?` · ${escape(r.process)}`:''}${r.realized_pnl!=null?` · ${usd(r.realized_pnl,{signed:true})} realized`:''}</p>`).join('')}</article>`).join(''):empty('No decisions recorded yet. A planned hold, trim, or pass belongs here as much as a buy.'))}</div>`;
}
function render(){
  const page=currentPage();
  $('breadcrumb').textContent=`Workspace / ${labels[page]}`;
  document.querySelectorAll('[data-page]').forEach(link=>{link.classList.toggle('active',link.dataset.page===page);if(link.dataset.page===page)link.setAttribute('aria-current','page');else link.removeAttribute('aria-current');});
  if(!data){main.innerHTML=failure?`<p class="alert" role="alert">${escape(failure)}</p>`:'<p class="muted" role="status">Loading your workspace…</p>';return;}
  main.innerHTML=(failure?`<p class="alert" role="alert">${escape(failure)}</p>`:'')+({overview,research,trades,journal,practice}[page])();
  if(page==='overview')updateHoldings();
}
function safeUrl(value){try{const u=new URL(value);return u.protocol==='https:'&&!u.username&&!u.password?u.href:null;}catch{return null;}}
const list=(title,items)=>items?.length?`<h3>${title}</h3><ul>${items.map(item=>`<li>${escape(item)}</li>`).join('')}</ul>`:'';
function briefIdentity(row){
  const name=row.decision_context?.company_name;
  return name?`<p class="brief-company">${escape(name)}${row.ticker?` · ${escape(row.ticker)}`:''}</p>`:'';
}
function briefDecisionContext(row){
  const c=row.decision_context;
  if(!c)return '';
  return `<div class="brief-decision"><section class="brief-conclusion"><h3>Investment takeaway</h3><p>${escape(c.takeaway)}</p></section><h3>What the company does</h3><p>${escape(c.business)}</p><h3>What the market expects</h3><p>${escape(c.expectations)}</p><div class="brief-scenarios"><section><h3>What could drive upside</h3><p>${escape(c.upside)}</p></section><section><h3>What could go wrong</h3><p>${escape(c.downside)}</p></section></div></div>`;
}
const briefStances={bullish:'Bullish',bearish:'Bearish',mixed:'Mixed',neutral:'Neutral',expectations:'Expectations only'};
function briefSources(title,sources){
  const cards=sources.map(s=>{
    const url=safeUrl(s.url);
    if(!url)return '';
    const stance=briefStances[s.stance];
    const details=[s.published_on?date(s.published_on):'',s.horizon].filter(Boolean).map(escape).join(' · ');
    return `<li class="brief-source"><div><a href="${escape(url)}" target="_blank" rel="noopener noreferrer">${escape(s.label)}</a>${stance?` ${tag(stance)}`:s.role?` ${tag(roleName[s.role]??s.role)}`:''}</div>${details?`<p class="meta">${details}</p>`:''}${s.finding?`<p>${escape(s.finding)}</p>`:''}</li>`;
  }).join('');
  return cards?`<h3>${title}</h3><ul class="brief-sources">${cards}</ul>`:'';
}
function openModal(body){modal.innerHTML=body;dialog.setAttribute('aria-labelledby','dialog-title');if(!dialog.open)dialog.showModal();}
function brief(id){
  const r=(data.research??[]).find(b=>String(b.id)===id);if(!r)return;selectedBrief=r;
  const sources=r.sources??[];
  openModal(`<div class="details-head"><div>${tag(kindName[r.kind]??r.kind,r.kind)} ${r.ticker?tag(r.ticker):''}</div><button class="btn" type="button" data-close>Close</button></div><h2 id="dialog-title">${escape(r.title)}</h2>${briefIdentity(r)}<p class="meta">Research as of ${date(r.date)}${r.event_date?` · Event ${date(r.event_date)}`:''}</p><p>${escape(r.summary)}</p>${briefDecisionContext(r)}${briefSources('What outside researchers are saying',sources.filter(s=>s.role==='independent'))}${list('Evidence',r.evidence)}${list('Risks and open questions',r.risks)}${r.invalidation?`<h3>What would change the view</h3><p>${escape(r.invalidation)}</p>`:''}${list('What to watch next',r.watch_next)}${briefSources('Primary and community sources',sources.filter(s=>s.role!=='independent'))}<button class="btn" type="button" data-copy-brief>Copy follow-up for Codex</button>`);
}
const field=(name,label,attrs='')=>`<label>${label}<input name="${name}" ${attrs}></label>`;
const area=(name,label)=>`<label>${label}<textarea name="${name}" required maxlength="3000"></textarea></label>`;
function form(kind,id){
  selectedBrief=null;
  const reviewing=kind==='review'; const d=reviewing?(data.decisions??[]).find(d=>String(d.id)===id):null;
  if(reviewing&&!d)return;
  openModal(`<div class="details-head"><h2 id="dialog-title">${reviewing?`Review ${escape(d.symbol)}`:'Record a decision'}</h2><button class="btn" type="button" data-close>Close</button></div><form data-kind="${kind}"${reviewing?` data-id="${id}"`:''}><p class="alert" role="alert" hidden></p>${reviewing?`${area('notes','What happened?')}<label>How closely did you follow the plan?<select name="process"><option value="">Choose later</option><option value="followed">Followed</option><option value="mixed">Partly followed</option><option value="deviated">Deviated</option></select></label><div class="form-grid">${field('observed_price','Observed price (optional)','type="number" min="0" step="any"')}${field('realized_pnl','Verified realized P&L (optional)','type="number" step="any"')}</div>`:`<div class="form-grid">${field('symbol','Ticker','required maxlength="20" autocomplete="off" placeholder="e.g. NET"')}<label>Decision<select name="action">${['buy','add','hold','trim','sell','pass'].map(x=>`<option value="${x}">${x[0].toUpperCase()+x.slice(1)}</option>`).join('')}</select></label></div>${area('thesis','Reasoning')}${area('invalidation','What would change your mind?')}<div class="form-grid">${field('review_on','Review date','required type="date"')}${field('reference_price','Reference price (optional)','type="number" min="0.00000001" step="any"')}${field('size_usd','Position size (optional)','type="number" min="0" step="any"')}${field('risk_usd','Planned risk (optional)','type="number" min="0" step="any"')}</div>`}<div class="actions"><button class="btn primary" type="submit">${reviewing?'Save review':'Save decision'}</button></div></form>`);
}
async function api(path,payload){const response=await fetch(path,payload===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});const body=await response.json();if(!response.ok)throw Error(body.error||'The dashboard request failed.');return body;}
async function load(){try{data=await api('/api/dashboard');failure='';}catch(e){failure=e.message;}render();}
async function refresh(){const b=$('refresh');refreshing=true;b.disabled=true;b.textContent='Refreshing…';try{data=await api('/api/refresh',{});failure=(data.warnings??[]).join(' ');notice('Robinhood data refreshed.');}catch(e){failure=e.message;}finally{refreshing=false;b.disabled=false;b.innerHTML=`${svg('refresh')} Refresh Robinhood`;render();}}
async function copy(text){try{await navigator.clipboard.writeText(text);notice('Copied. Paste it into your Codex chat.');}catch{notice('Clipboard unavailable. Select and copy the prompt.');openModal(`<h2 id="dialog-title">Ask Codex</h2><p>${escape(text)}</p><button class="btn" type="button" data-close>Close</button>`);}}
$('refresh').addEventListener('click',refresh);$('copy').addEventListener('click',()=>copy(prompts[currentPage()]));
window.addEventListener('hashchange',()=>{render();main.focus();});
document.addEventListener('input',e=>{if(e.target.id==='holding-query'){holdingsView.query=e.target.value;updateHoldings();}});
document.addEventListener('change',e=>{
  if(e.target.id==='holding-performance')holdingsView.performance=e.target.value;
  else if(e.target.id==='holding-sort'){holdingsView.sort=e.target.value;holdingsView.direction=e.target.value==='symbol'?'asc':'desc';}
  else return;
  updateHoldings();
});
document.addEventListener('click',e=>{
  const button=e.target.closest('button');
  if(!button)return;
  const sort=button.dataset.holdingSort;
  if(button.id==='holding-direction'||sort===holdingsView.sort)holdingsView.direction=holdingsView.direction==='asc'?'desc':'asc';
  else if(sort){holdingsView.sort=sort;holdingsView.direction=sort==='symbol'?'asc':'desc';}
  else return;
  updateHoldings();
});
document.addEventListener('input',e=>{if(e.target.id==='research-query'){query=e.target.value;$('research-results').innerHTML=researchResults();}});
document.addEventListener('change',e=>{if(e.target.id==='research-kind'){researchKind=e.target.value;$('research-results').innerHTML=researchResults();}});
document.addEventListener('click',async e=>{
  const button=e.target.closest('button[data-research-view],button[data-research-pref]');
  if(!button)return;
  if(button.dataset.researchView){
    researchView=button.dataset.researchView;
    document.querySelectorAll('[data-research-view]').forEach(tab=>tab.setAttribute('aria-pressed',String(tab===button)));
    $('research-results').innerHTML=researchResults();
    return;
  }
  const card=button.closest('[data-research-card]');
  const id=card?.dataset.researchCard, field=button.dataset.researchPref;
  if(!id||researchWrites.has(id))return;
  const retainFocus=document.activeElement===button, desired=!briefPreference(id)[field];
  researchWrites.add(id);
  card.querySelectorAll('[data-research-pref]').forEach(control=>control.disabled=true);
  try{
    const result=await api('/api/research/preferences',{id:Number(id),[field]:desired});
    data.research_preferences={...data.research_preferences,[id]:{starred:result.starred,dismissed:result.dismissed}};
    notice(field==='starred'?(desired?'Brief starred.':'Star removed.'):(desired?'Brief moved to Dismissed.':'Brief restored.'));
  }catch(error){notice(error.message);}
  finally{
    researchWrites.delete(id);
    const results=$('research-results');
    if(results){
      const active=document.activeElement;
      results.innerHTML=researchResults();
      if(retainFocus&&!dialog.open&&(active===button||active===document.body)){
        const focused=results.querySelector(`[data-research-card="${CSS.escape(id)}"] [data-research-pref="${field}"]`);
        (focused??document.querySelector('[data-research-view][aria-pressed="true"]'))?.focus();
      }
    }
  }
});
document.addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;if(b.hasAttribute('data-close'))dialog.close();else if(b.dataset.brief)brief(b.dataset.brief);else if(b.hasAttribute('data-decision'))form('decision');else if(b.dataset.review)form('review',b.dataset.review);else if(b.hasAttribute('data-copy-brief')&&selectedBrief)copy(`Review the Portfolio Desk brief “${selectedBrief.title}” dated ${selectedBrief.date}. Update the evidence for and against the thesis, explain what would change your view, and cite the sources.`);});
dialog.addEventListener('click',e=>{if(e.target===dialog)dialog.close();});
document.addEventListener('click',e=>{
  const button=e.target.closest('button[data-trade-symbol],button[data-copy-trade]');
  if(!button)return;
  if(button.dataset.tradeSymbol){openTradeReview(button.dataset.tradeSymbol,button.dataset.tradeIndex);return;}
  const exit=button.dataset.tradeIndex===undefined?null:data.trades?.entries?.[Number(button.dataset.tradeIndex)];
  copy(reviewPrompt(button.dataset.copyTrade,exit));
});
dialog.addEventListener('submit',async e=>{e.preventDefault();const form=e.target;const payload=Object.fromEntries([...new FormData(form)].filter(([,value])=>String(value).trim()));if(form.dataset.id)payload.id=Number(form.dataset.id);const b=form.querySelector('[type=submit]'), error=form.querySelector('[role=alert]');b.disabled=true;error.hidden=true;try{data=await api(form.dataset.kind==='decision'?'/api/decisions':'/api/reviews',payload);failure='';dialog.close();render();notice('Saved to your local journal.');}catch(ex){error.textContent=ex.message;error.hidden=false;}finally{b.disabled=false;}});
load();
let savedRefreshInFlight=false;
async function refreshSavedDashboard(){
  if(savedRefreshInFlight||refreshing||researchWrites.size||dialog.open||document.activeElement?.matches('input,select,textarea'))return;
  savedRefreshInFlight=true;
  const originalData=data;
  try{
    const next=await api('/api/dashboard');
    if(data===originalData&&!refreshing&&!researchWrites.size&&!dialog.open&&
      !document.activeElement?.matches('input,select,textarea')&&JSON.stringify(next)!==JSON.stringify(data)){
      data=next;
      render();
    }
  }catch{/* Keep the saved view during a brief server interruption. */}
  finally{savedRefreshInFlight=false;}
}
window.addEventListener('focus',refreshSavedDashboard);
window.setInterval(()=>{
  if(currentPage()==='practice'&&document.visibilityState==='visible')refreshSavedDashboard();
},30000);

function paperHoldings(positions){
  if(!positions.length)return panel('Paper holdings','Your open simulated investments.',empty('No open paper positions.'));
  const cards=positions.map(position=>{
    const instrument=position.instrument??{};
    const option=instrument.kind==='option';
    const quantity=num(position.quantity);
    const multiplier=option?num(instrument.multiplier??100):1;
    const cost=num(position.entry_execution?.entry_cost??position.entry_cost);
    const bid=num(position.last_price);
    const canValue=quantity>0&&multiplier>0&&bid>0&&position.quote_as_of&&position.quote_status!=='awaiting_settlement';
    const savedValue=canValue?bid*quantity*multiplier:null;
    const gain=Number.isFinite(savedValue)&&Number.isFinite(cost)?savedValue-cost:null;
    const gainPct=cost>0&&Number.isFinite(gain)?gain/cost*100:null;
    const average=quantity>0&&multiplier>0&&Number.isFinite(cost)?cost/(quantity*multiplier):null;
    const ticker=instrument.symbol??position.prediction?.symbol??'—';
    const researchKey=position.prediction?.evidence?.research_key;
    const company=(data.research??[]).find(brief=>brief.key===researchKey)?.decision_context?.company_name;
    const contract=option?`${instrument.expiration??''} · ${usd(instrument.strike)} ${instrument.option_type??''}`:'Stock';
    const quoteNote=position.quote_status==='awaiting_settlement'?'Awaiting settlement':
      position.quote_status==='fresh'?'Latest saved quote':'Price update pending';
    const field=(label,value)=>`<div><dt>${label}</dt><dd>${value}</dd></div>`;
    return `<article class="paper-holding" data-paper-symbol="${escape(ticker)}">
      <div class="paper-holding-head">
        <div><h3>${escape(ticker)}</h3><p>${escape(company??contract)}</p>${company&&option?`<p>${escape(contract)}</p>`:''}</div>
        <div class="paper-holding-return ${sign(gain)}"><span>Total return</span><strong>${usd(gain,{signed:true})}</strong><small>${holdingPct(gainPct,{signed:true})}</small></div>
      </div>
      <dl class="paper-holding-stats">
        ${field(option?'Contracts':'Shares',Number.isFinite(quantity)?escape(holdingNumber.format(quantity)):'—')}
        ${field('Average buy price',usd(average))}
        ${field('Last saved bid',usd(bid))}
        ${field('Cost basis',usd(cost))}
        ${field('Value at saved bid',usd(savedValue))}
        ${field('Bought',escape(paperValuationTime(position.opened_at)))}
      </dl>
      <p class="paper-holding-quote"><span class="${position.quote_status==='fresh'?'':'paper-quote-pending'}">${escape(quoteNote)}</span>${position.quote_as_of?` · ${escape(paperValuationTime(position.quote_as_of))}`:''}</p>
    </article>`;
  }).join('');
  return panel('Paper holdings','Simulated positions · returns include entry costs and are before exit costs.',
    `<div class="paper-holdings-grid">${cards}</div>`);
}

function practice(){
  const p=data.paper??{}, trades=p.trade_history??[], positions=p.open_positions??[], predictions=p.predictions??[];
  const edge=data.paper_evidence??{}, portfolio=edge.portfolio??{}, risk=portfolio.risk??{};
  const valuation=portfolio.valuation_source==='saved_snapshot'?`Saved ${paperValuationTime(portfolio.valuation_at)} · current marks unavailable`:'Marked at available liquidation prices';
  const value=x=>x===null||x===undefined?'—':escape(x);
  const displayGroup=(title,groups)=>{
    const rows=Array.isArray(groups)?groups:Object.entries(groups??{}).map(([group,g])=>({group,...g}));
    return panel(title,'Forward observations only.',rows.length?table([['Group'],['Predictions',1],['Closed',1],['Avg. net return',1],['Direction scored',1],['Directional accuracy',1]],rows.map(g=>'<tr>'+cell(escape(g.group??g.label??g.strategy??'—'))+cell(value(g.prediction_count),'number')+cell(value(g.completed_trade_count),'number')+cell(holdingPct(g.mean_return_pct),'number')+cell(value(g.direction_count),'number')+cell(paperRate(g.direction_accuracy),'number')+'</tr>')):empty('No predictions in this group.'));
  };
  const histories=(p.equity_history??[]).filter(r=>Number.isFinite(num(r.equity)));
  const equityBody=paperCurve(histories);
  return heading('Paper trading lab','Test a thesis with simulated capital. Compare the original prediction with what happened.',tag('SIMULATION'))+
    '<div class="metrics">'+metric('Virtual equity',usd(portfolio.equity??p.equity),valuation,'lead')+metric('Buying power',usd(p.buying_power??p.cash),'Current virtual cash')+metric('Net P&L',usd(portfolio.net_pnl??p.net_pnl,{signed:true}),portfolio.valuation_source==='saved_snapshot'?`Through ${paperValuationTime(portfolio.valuation_at)} after modeled costs`:'After modeled costs')+metric('Maximum drawdown',holdingPct(risk.max_drawdown_pct??p.max_drawdown_pct),`${escape(risk.equity_snapshot_count??0)} saved valuations`)+'</div>'+
    '<div class="paper-holdings-panel">'+paperHoldings(positions)+'</div>'+
    '<div class="layout">'+panel('Paper equity history','Virtual account value and matched SPY returns.',equityBody)+paperTradingPerformance(edge,p)+'</div>'+
    '<div class="layout">'+paperPredictionPerformance(edge.overall??{})+paperRiskPerformance(portfolio)+'</div>'+
    '<div class="stack">'+paperIntraday(data.paper_intraday)+paperOvernight(data.paper_overnight)+paperDecisionHistory(data.paper_decisions??{})+panel('Market research','Run the deterministic stock analysis or check the next seven days of confirmed earnings.',
      '<form id="paper-analysis" class="paper-analysis"><label>Stock symbol<input name="symbol" required maxlength="20" placeholder="e.g. NVDA"></label><div class="actions"><button type="submit" class="btn primary">Analyze stock</button><button type="button" class="btn" id="paper-earnings">Upcoming earnings</button></div></form><div id="paper-analysis-result" role="status"></div>')+
    panel('Position plans','Original thesis, risk checks and exit rules.',positions.length?positions.map(x=>practiceEntry(x,false)).join(''):empty('Position plans appear when Paper Lab opens a simulated investment.'))+
    panel('Closed practice trades','Simulated executions and recorded outcomes.',trades.length?trades.map(x=>practiceEntry(x,true)).join(''):empty('Completed trades and their feedback will appear here.'))+
    panel('Research memory','Original predictions are immutable. Later evidence is appended.',predictions.length?predictions.map(x=>practiceEntry(x,false,true)).join(''):empty('No predictions recorded yet. Save one before observing the outcome.'))+
    displayGroup('Results by strategy',edge.by_strategy??p.strategy_performance)+displayGroup('Results by ticker',edge.by_ticker??p.ticker_performance)+displayGroup('Results by market condition',edge.by_regime??p.regime_performance)+displayGroup('Results by model version',edge.by_model_version??p.model_performance)+displayGroup('Results by forecast horizon (days)',edge.by_horizon_days)+'</div>';
}
function paperRate(value){return Number.isFinite(num(value))?holdingPct(num(value)*100,{digits:1}):'—';}
function paperInterval(bounds){return Array.isArray(bounds)?` · 95% interval ${paperRate(bounds[0])}–${paperRate(bounds[1])}`:'';}
function paperValuationTime(value){const at=new Date(value??'');return Number.isFinite(+at)?holdingQuoteTime.format(at):'—';}
const paperStageLabels={execution:'Paper execution',analyst:'Analyst decision',brief_validation:'Source validation',
  research_save:'Research storage',research_readiness:'Research readiness',quantitative_screen:'Market screen',
  calendar:'Event calendar',discovery_source:'Discovery source',analyst_response:'Analyst response'};
const paperHorizonLabels={'1_session':'One session','5_sessions':'Five sessions',forecast:'Declared forecast'};
const paperStatusLabels={accepted:'Passed this stage',rejected:'Rejected',skipped:'Skipped',unavailable:'Unavailable',pass:'Passed on trade'};
const paperDecisionLabel=(labels,key)=>escape(Object.hasOwn(labels,key)?labels[key]:String(key??'').replaceAll('_',' '));
function paperIntraday(receipt){
  if(!receipt)return '';
  const observed=receipt.observed_symbols?.length??0,requested=receipt.requested_symbols?.length??0;
  const complete=Object.values(receipt.by_symbol??{}).map(x=>x.last_completed_at).filter(Boolean).sort().at(-1);
  return panel('Intraday monitor','Last recorded market sample',paperMetricList([
    ['Completed through',escape(paperValuationTime(complete))],
    ['Symbols observed',escape(`${observed} of ${requested}`)],
    ['New bars saved',escape(receipt.inserted??0)],
  ]));
}
function paperOvernight(checkpoint){
  if(!checkpoint?.as_of)return '';
  const next=checkpoint.next_review_tickers??[];
  return panel('Overnight checkpoint',escape(paperValuationTime(checkpoint.as_of)),paperMetricList([
    ['Observed SPY move',holdingPct(checkpoint.spy_observed_move_pct,{signed:true}),`${escape(checkpoint.spy_observed_bars)} completed bars`],
    ['Follow-up',next.length?escape(next.join(', ')):escape(checkpoint.summary)],
  ]));
}
function paperDecisionHistory(log){
  if(!log.recent?.length)return panel('Paper Lab decisions','Recent screening and virtual trade decisions.',empty('A Paper Lab run has yet to record a decision here.'));
  const statuses=['accepted','rejected','skipped','unavailable','pass'];
  const distribution=table([['Stage'],['Passed stage',1],['Rejected',1],['Skipped',1],['Unavailable',1],['Passed on trade',1]],
    (log.distribution??[]).map(row=>'<tr>'+cell(paperDecisionLabel(paperStageLabels,row.stage))+
      statuses.map(status=>cell(escape(row.counts?.[status]??0),'number')).join('')+'</tr>'));
  const records=log.recent.map(row=>paperDecisionRecord(row)).join('');
  const note=`Latest recorded run · ${paperValuationTime(log.recorded_at)} · showing ${escape(log.recent.length)} of ${escape(log.record_count??0)} records.`;
  return panel('Paper Lab decisions',note,`<details class="practice-entry"><summary>Decision counts by stage</summary>${distribution}</details>${records}`);
}
function paperDecisionRecord(row){
  const name=escape(row.ticker??'Run decision'), stage=paperDecisionLabel(paperStageLabels,row.stage);
  const status=paperDecisionLabel(paperStatusLabels,row.disposition);
  const renderValue=value=>escape(typeof value==='object'?JSON.stringify(value):value);
  const reasons=(row.reasons??[]).map(reason=>'<li>'+escape(reason.message)+
    (reason.threshold!=null?` <strong>Threshold</strong> ${renderValue(reason.threshold)}`:'')+
    (reason.observed!=null?` <strong>Observed</strong> ${renderValue(reason.observed)}`:'')+'</li>').join('');
  const assessments=new Map((row.assessments??[]).map(assessment=>[assessment.horizon,assessment]));
  const horizons=Object.entries(row.horizons??{}).map(([key,horizon])=>{
    const outcome=assessments.get(key);
    const status=outcome?'Observed':horizon.status==='unavailable'?'Data unavailable':'Waiting';
    const score=outcome?.direction_correct===true?'Correct':outcome?.direction_correct===false?'Incorrect':'—';
    return '<tr>'+cell(paperDecisionLabel(paperHorizonLabels,key))+cell(paperValuationTime(horizon.target_at))+
      cell(status)+cell(holdingPct(outcome?.market_return_pct,{signed:true}),'number')+
      cell(holdingPct(outcome?.benchmark_return_pct,{signed:true}),'number')+cell(score)+'</tr>';
  });
  const outcome=horizons.length?'<h3>Follow-up</h3>'+table([['Horizon'],['As of'],['Status'],['Market move',1],['SPY move',1],['Direction score']],horizons):'';
  const forecast=row.forecast?`<p><strong>Forecast</strong> ${escape(row.forecast.direction)} · ${holdingPct(row.forecast.expected_return_pct,{signed:true})}</p>`:'';
  const evidence=row.evidence&&Object.keys(row.evidence).length?`<details class="practice-entry"><summary>Evidence available at the time</summary><pre>${escape(JSON.stringify(row.evidence,null,2))}</pre></details>`:'';
  return `<details class="journal-item practice-entry"><summary><strong>${name}</strong> · ${stage} · ${status}</summary>`+
    `<p class="meta">${paperValuationTime(row.decision_at??row.recorded_at)} · ${paperDecisionLabel({},row.source)} · ${escape(row.policy??'')}${row.model?` · ${escape(row.model)}`:''}</p>`+
    (reasons?`<ul>${reasons}</ul>`:'')+forecast+outcome+evidence+'</details>';
}
function paperMetricList(rows){
  return '<dl class="paper-metrics">'+rows.map(([label,value,note])=>`<div><dt>${label}</dt><dd>${value}${note?`<small>${note}</small>`:''}</dd></div>`).join('')+'</dl>';
}
function paperTradingPerformance(edge,book){
  const trading=edge.trading??{}, portfolio=edge.portfolio??{};
  const wins=trading.winning_trade_count??0, losses=trading.losing_trade_count??0;
  return panel('Trading performance','Completed simulations after modeled execution costs.',paperMetricList([
    ['Portfolio return',holdingPct(portfolio.net_total_return_pct,{signed:true}),portfolio.valuation_source==='saved_snapshot'?`Since starting cash through ${paperValuationTime(portfolio.valuation_at)}`:'Since starting cash'],
    ['Realized net P&L',usd(trading.realized_net_pnl??book.realized_pnl,{signed:true}),`${escape(trading.net_pnl_sample_count??0)} of ${escape(trading.closed_trade_count??0)} closed trades`],
    ['Unrealized P&L',usd(book.unrealized_pnl,{signed:true})],
    ['Win rate',paperRate(trading.win_fraction),`${escape(wins)} ${wins===1?'win':'wins'} · ${escape(losses)} ${losses===1?'loss':'losses'} · ${escape(trading.flat_trade_count??0)} flat${paperInterval(trading.win_fraction_interval_95)}`],
    ['Average win / loss',`${usd(trading.average_win,{signed:true})} / ${usd(trading.average_loss,{signed:true})}`],
  ]));
}
function paperPredictionPerformance(stats){
  const number=(value,digits=2)=>Number.isFinite(num(value))?num(value).toFixed(digits):'—';
  const error=value=>Number.isFinite(num(value))?`${number(value)} pp`:'—';
  return panel('Prediction performance',`${escape(stats.prediction_count??0)} recorded predictions. Rates assume independent observations, so shared exposure can widen uncertainty.`,paperMetricList([
    ['Directional accuracy',paperRate(stats.direction_accuracy),`${escape(stats.direction_correct_count??0)} of ${escape(stats.direction_count??0)} scored${paperInterval(stats.direction_accuracy_interval_95)}`],
    ['Underlying move magnitude error',error(stats.mean_absolute_move_magnitude_error_pct),`${escape(stats.underlying_forecast_pair_count??0)} paired forecasts · mean absolute magnitude error`],
    ['Underlying return error',error(stats.mean_absolute_underlying_forecast_error_pct),`${escape(stats.underlying_forecast_pair_count??0)} paired forecasts · includes direction`],
    ['Trade return forecast error',error(stats.mean_absolute_forecast_error_pct),`${escape(stats.forecast_pair_count??0)} paired closed trades`],
    ['Confidence calibration',number(stats.calibration?.brier_score,3),`${escape(stats.calibration?.count??0)} scored · Brier score, lower is better`],
  ]));
}
function paperRiskPerformance(portfolio){
  const risk=portfolio.risk??{}, concentration=risk.concentration??{}, benchmark=portfolio.matched_benchmark??{};
  const benchmarkWindow=benchmark.start&&benchmark.end?`${date(benchmark.start)}–${date(benchmark.end)} · ${escape(benchmark.samples)} matched valuations`:'Awaiting two matched valuations';
  const difference=value=>Number.isFinite(num(value))?`${num(value)>0?'+':''}${num(value).toFixed(2)} pp`:'—';
  return panel('Risk and benchmarks','Saved valuations can miss changes between observations.',paperMetricList([
    ['Sampled return volatility',holdingPct(risk.sampled_period_volatility_pct),`${escape(risk.return_sample_count??0)} intervals across ${escape(risk.sampled_day_count??0)} Eastern dates · nonannualized`],
    ['Largest symbol exposure',holdingPct(concentration.largest_symbol_weight_pct),`${concentration.largest_symbol?`${escape(concentration.largest_symbol)} · `:''}${escape(concentration.marked_position_count??0)} of ${escape(concentration.open_position_count??0)} positions marked by liquidation value`],
    ['Matched paper return',holdingPct(benchmark.portfolio_return_pct,{signed:true}),benchmarkWindow],
    ['Matched SPY price return',holdingPct(benchmark.price_return_pct,{signed:true})],
    ['Matched cash return',holdingPct(benchmark.cash_return_pct),'Zero-interest cash baseline'],
    ['Paper minus SPY / cash',`${difference(benchmark.active_return_pct)} / ${difference(benchmark.active_return_vs_cash_pct)}`],
  ]));
}
async function paperResearch(form, earnings=false){
  const result=$('paper-analysis-result');
  if(!result)return;
  const buttons=form.querySelectorAll('button');
  buttons.forEach(b=>b.disabled=true);
  result.textContent='Loading market data…';
  try{
    const response=await api(earnings?'/api/paper/earnings':'/api/paper/analyze',earnings?{}:{symbol:new FormData(form).get('symbol')});
    if(earnings){
      const rows=(response.events??[]).slice().sort((a,b)=>String(a.report?.date).localeCompare(String(b.report?.date)));
      result.innerHTML=rows.length?table([['Ticker'],['Report date'],['Session'],['EPS estimate',1]],rows.map(x=>'<tr>'+cell(escape(x.symbol))+cell(date(x.report?.date))+cell(escape(x.report?.timing??'—'))+cell(escape(x.eps?.estimate??'—'),'number')+'</tr>')):empty('No confirmed upcoming reports in this window.');
    }else{
      const t=response.technicals??{}, h=response.earnings_history??{}, n=(value,suffix='')=>value==null?'—':Number(value).toFixed(2)+suffix;
      result.innerHTML='<h3>'+escape(response.symbol)+' · completed daily bars</h3>'+table([['Last close',1],['RSI 14',1],['SMA 50',1],['ATR 14',1],['20-day momentum',1],['Earnings median absolute move',1]],['<tr>'+cell(usd(t.last_close),'number')+cell(n(t.rsi_14),'number')+cell(usd(t.sma?.['50']),'number')+cell(usd(t.atr_14),'number')+cell(n(t.momentum_20_pct,'%'),'number')+cell(n(h.median_absolute_move_pct,'%'),'number')+'</tr>'])+'<p class="meta">'+escape(t.bar_count??0)+' observed bars · '+escape(h.sample_size??0)+' measured earnings reactions</p><details class="practice-entry"><summary>Inspect inputs and metrics</summary><pre>'+escape(JSON.stringify(response,null,2))+'</pre></details>';
    }
  }catch(error){result.textContent=error.message;}finally{buttons.forEach(b=>b.disabled=false);}
}
document.addEventListener('submit',event=>{if(event.target.id==='paper-analysis'){event.preventDefault();paperResearch(event.target);}});
document.addEventListener('click',event=>{if(event.target.closest('#paper-earnings'))paperResearch($('paper-analysis'),true);});
function practiceEntry(entry,closed,researchOnly=false){
  const p=entry.prediction??entry, instrument=entry.instrument??p.instrument??{};
  const exp=instrument.expiration??instrument.expires_at;
  const rawOutcome=closed?{outcome:entry.outcome, reviews:entry.reviews??[], realized_return_pct:entry.return_pct, benchmark_return_pct:entry.benchmark_return_pct, implied_volatility_change:entry.implied_volatility_change}:p.observations;
  const outcome=rawOutcome&&(!Array.isArray(rawOutcome)||rawOutcome.length)?'<h3>Outcome and feedback</h3><pre>'+escape(JSON.stringify(rawOutcome,null,2))+'</pre>':'';
  return '<details class="journal-item practice-entry"><summary><strong>'+escape(instrument.symbol??p.symbol??'Prediction')+'</strong> · '+escape(p.strategy??instrument.kind??'')+
  (exp?' · '+escape(instrument.option_type??'')+' '+escape(instrument.strike??'')+' · '+escape(exp):'')+(researchOnly?'':' · '+usd(closed?entry.realized_pnl??entry.pnl:entry.unrealized_pnl,{signed:true}))+'</summary>'+
  '<p><strong>Original thesis</strong> '+escape(p.thesis??'—')+'</p><p><strong>Prediction</strong> '+escape(p.direction??'—')+' · '+escape(p.horizon_days??'—')+' days</p>'+
  '<p><strong>Exit plan</strong> '+escape(p.exit_plan??'—')+'</p>'+
  (researchOnly?'':'<p class="meta">Quantity '+escape(entry.quantity??'—')+' · Entry '+usd(entry.entry_price)+' · '+(closed?'Exit':'Last mark')+' '+usd(closed?entry.exit_price:entry.last_price??entry.mark_price)+'</p>')+
  (p.evidence?'<h3>Evidence at the time</h3><pre>'+escape(JSON.stringify(p.evidence,null,2))+'</pre>':'')+(entry.entry_execution?.validation?'<h3>Entry validation</h3><pre>'+escape(JSON.stringify(entry.entry_execution.validation,null,2))+'</pre>':'')+outcome+'</details>';
}
function paperCurve(rows){
  return historyChart('paper',chartPoints(rows,row=>row.created_at,row=>row.equity),
    'Paper equity','No complete paper valuations have been saved yet.');
}
