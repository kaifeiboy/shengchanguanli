#!/usr/bin/env python3
# 从真实 index.html 抽取 OverlayManager 核心 + 子级返回代码（按锚点 brace-match），注入 mock 后跑场景。
# 覆盖：弹层栈核心（S1-S5）+ 子级返回（S6-S9）。验证「返回优先收起弹层内子级」。
import subprocess, os, re, sys

SRC = r"E:/workaaa/shengchanguanli/src/Platform/wwwroot/index.html"
NODE = r"C:/Users/Administrator/.workbuddy/binaries/node/versions/22.22.2-6/node.exe"
OUT  = r"E:/workaaa/shengchanguanli/.tmp_ov_harness.js"

with open(SRC, encoding="utf-8") as f:
    L = f.readlines()

def idx_of(sub):
    for i,l in enumerate(L):
        if sub in l: return i
    raise SystemExit("anchor not found: "+sub)

def brace_match(start):
    # start = line index where the block opens with '{' on some line; find matching '}'
    depth = 0; opened = False
    for i in range(start, len(L)):
        for ch in L[i]:
            if ch == '{': depth += 1; opened = True
            elif ch == '}':
                depth -= 1
                if opened and depth == 0:
                    return i  # line index of closing brace
    raise SystemExit("unbalanced at "+str(start))

# 1) 核心：const OverlayStack -> 结束于 _ovConfirm 的闭括号
s1 = idx_of("const OverlayStack = [];")
e1 = idx_of("_ovRegister('ov-ov-confirm'")      # _ovConfirm 最后一行
e1 = e1 + 1                                      # 下一行是函数闭括号
block_core = "".join(L[s1:e1+1])

# 2) _navBack（brace match）
sb = idx_of("function _navBack(){")
eb = brace_match(sb)
block_navback = "".join(L[sb:eb+1])

# 3) popstate 处理器（brace match）
sp = idx_of("window.addEventListener('popstate'")
ep = brace_match(sp)
block_popstate = "".join(L[sp:ep+1])

core = block_core + "\n" + block_navback + "\n" + block_popstate + "\nfunction esc(s){ return String(s); }\n"

mocks = r"""
// ===== mock 环境 =====
let __pushCalls=0, __backCalls=0;
const history = {
  _stack:[{}],
  pushState(s){ this._stack.push(s); __pushCalls++; },
  replaceState(s){ this._stack[this._stack.length-1]=s; },
  back(){ if(this._stack.length>1){ this._stack.pop(); __backCalls++; __firePopstate(); } },
  go(k){ if(k<0){ for(let i=0;i<(-k) && this._stack.length>1;i++){ this._stack.pop(); __backCalls++; } __firePopstate(); } },
};
let __ph=[];
function __firePopstate(){ for(const h of __ph) h({state: history._stack[history._stack.length-1]}); }
window = { addEventListener:(t,h)=>{ if(t==='popstate') __ph.push(h); } };
let __chrome=0;
function _syncPlatformChrome(){ __chrome++; }
function _navSyncFromHash(){}
function _updateNavTitle(){}
function attachSwipeDismiss(){}
let _navStack=[];
function $(s){ return null; }
function __mkEl(){
  return { style:{}, _c:[], innerHTML:'', classList:{add(){},remove(){}}, appendChild(c){this._c.push(c);},
    remove(){}, querySelector(){return __mkEl();}, addEventListener(){}, set onclick(v){}, get onclick(){return null;} };
}
const document = { createElement:()=>__mkEl(), body:{appendChild(){}}, getElementById:()=>null };
"""

harness = mocks + "\n// ===== 真实源码 =====\n" + core + r"""
// ===== 场景 =====
let __fails=0;
function ok(name,cond){ console.log((cond?'PASS':'FAIL')+' '+name); if(!cond) __fails++; }
async function drain(){ await new Promise(r=>setTimeout(r,0)); await new Promise(r=>setTimeout(r,0)); }
function reset(){ OverlayStack.length=0; _subStack.length=0; history._stack=[{}]; __pushCalls=0; __backCalls=0; _ovClosing=false; _subClosing=false; }

(async function(){
  // ===== 核心（S1-S5，回归） =====
  reset(); _ovRegister('ov-a',null,{});
  ok("S1 register pushes history", __pushCalls===1 && OverlayStack.length===1 && OverlayStack[0].id==='ov-a');
  __backCalls=0; __ph.forEach(h=>h({}));
  ok("S1b pop closes top", OverlayStack.length===0 && __backCalls===0);

  reset(); let s2c=0; _ovRegister('ov-b',null,{onClose:()=>{s2c++;}}); _ovRequestClose('ov-b'); await drain();
  ok("S2 requestClose tears down + history.back", OverlayStack.length===0 && __backCalls===1 && s2c===1);

  reset(); let s3a=0,s3b=0; _ovRegister('ov-a',null,{onClose:()=>{s3a++;}}); _ovRegister('ov-b',null,{onClose:()=>{s3b++;}});
  ok("S3 nested registered", OverlayStack.length===2 && _ovTop().id==='ov-b');
  history.back();
  ok("S3 back closes top only", OverlayStack.length===1 && OverlayStack[0].id==='ov-a' && s3b===1 && s3a===0);
  history.back();
  ok("S3 back closes a", OverlayStack.length===0 && s3a===1);

  reset(); let s4c=0; let gv=null; _ovRegister('ov-g',null,{onClose:()=>{s4c++;}, onBeforeClose:()=>Promise.resolve(gv)});
  gv=false; _ovRequestClose('ov-g'); await drain();
  ok("S4 guard pauses (false)", OverlayStack.length===1 && s4c===0 && __backCalls===0);
  gv=true; _ovRequestClose('ov-g'); await drain();
  ok("S4 confirm closes (true)", OverlayStack.length===0 && s4c===1 && __backCalls===1);

  // S5: 脏数据守卫 + 确认弹层嵌套（直接驱动守卫 Promise）
  reset(); let s5c=0; let s5res=null;
  _ovRegister('ov-br',null,{onClose:()=>{s5c++;}, onBeforeClose:()=> new Promise(r=>{ s5res=r; _ovConfirm('放弃？', (v)=>{ r(v); }); })});
  _ovRequestClose('ov-br'); await drain();
  ok("S5 confirm overlay over br (stack=2)", OverlayStack.length===2 && OverlayStack[1].id==='ov-ov-confirm');
  s5res(false); await drain();   // 保留：守卫解析 false
  ok("S5b keep: br stays, confirm overlay present", OverlayStack.length===2 && OverlayStack[0].id==='ov-br' && s5c===0);
  __ph.forEach(h=>h({})); await drain();   // 物理返回关顶部确认层
  ok("S5c closing confirm (top) leaves br", OverlayStack.length===1 && OverlayStack[0].id==='ov-br' && s5c===0);
  reset(); s5c=0; let s5r2=null;
  _ovRegister('ov-br',null,{onClose:()=>{s5c++;}, onBeforeClose:()=> new Promise(r=>{ s5r2=r; _ovConfirm('放弃？', (v)=>{ r(v); }); })});
  _ovRequestClose('ov-br'); await drain();
  s5r2(true); await drain();    // 放弃：守卫解析 true → proceed 关 br
  _ovRequestClose('ov-ov-confirm'); await drain();  // 顺带关确认层（模拟 cfYes 内 _ovRequestClose）
  ok("S5d discard: br torn down + confirm closed", OverlayStack.length===0 && s5c===1);

  // ===== 子级返回（S6-S9） =====
  // S6: 弹层+子级 → 物理返回优先收起子级（弹层仍开）
  reset(); let s6c=0; _ovRegister('ov-drawer',null,{}); _openSub('ov-drawer','menu-usage',()=>{s6c++;});
  ok("S6 sub opened (stack=2)", OverlayStack.length===1 && _subStack.length===1);
  __backCalls=0; history.back(); await drain();
  ok("S6 physical back collapses sub, overlay stays", _subStack.length===0 && s6c===1 && OverlayStack.length===1 && __backCalls===1);
  history.back(); await drain();
  ok("S6b physical back closes overlay", OverlayStack.length===0);

  // S7: 弹层+子级 → _navBack（左缘手势/顶部返回钮）收起子级
  reset(); let s7c=0; _ovRegister('ov-drawer',null,{}); _openSub('ov-drawer','menu-usage',()=>{s7c++;});
  _navBack(); await drain();
  ok("S7 navBack collapses sub (overlay stays)", _subStack.length===0 && s7c===1 && OverlayStack.length===1);

  // S8: 弹层+子级 → 关闭弹层（连带 drain 子级，一次性退 history）
  reset(); let s8c=0; _ovRegister('ov-drawer',null,{onClose:()=>{s8c++;}}); _openSub('ov-drawer','menu-usage',()=>{});
  _ovRequestClose('ov-drawer'); await drain();
  ok("S8 close overlay drains sub + closes (no sub-collapse)", OverlayStack.length===0 && _subStack.length===0 && s8c===1 && __backCalls===2);

  // S9: 弹层A+子级A，再开弹层B；关B不影响A子级（scope 保护）；关A才连带 drain
  reset(); let s9c=0; _ovRegister('ov-a',null,{}); _openSub('ov-a','sub-a',()=>{s9c++;}); _ovRegister('ov-b',null,{});
  _ovRequestClose('ov-b'); await drain();
  ok("S9 closing B preserves A sub", OverlayStack.length===1 && _subStack.length===1 && s9c===0);
  _ovRequestClose('ov-a'); await drain();
  ok("S9 closing A drains its sub", OverlayStack.length===0 && _subStack.length===0 && s9c===0);

  // S10: 子级 scope 不匹配时不误伤（弹层A子级 + 弹层B为顶 → 物理返回先关B，不碰A子级）
  reset(); let s10c=0; _ovRegister('ov-a',null,{}); _openSub('ov-a','sub-a',()=>{s10c++;}); _ovRegister('ov-b',null,{});
  history.back(); await drain();   // 物理返回关 B
  ok("S10 physical back closes B (top), A sub intact", OverlayStack.length===1 && _subStack.length===1 && s10c===0);

  // S11: 回归——模块"更多"父弹层 + 子级共存（修复关/开竞态后，父弹层不再被提前关掉）
  reset(); _ovRegister('ov-mod-more',null,{}); _openSub('ov-mod-more','mod-unbindauth',function(){});
  ok("S11 module-more: parent + sub coexist (no close/open race)", OverlayStack.length===1 && _subStack.length===1);
  history.back(); await drain();   // 物理返回 → 收起子级回列表，父弹层仍开
  ok("S11 back collapses sub to list, more stays", _subStack.length===0 && OverlayStack.length===1);
  history.back(); await drain();   // 再返回 → 关"更多"弹层
  ok("S11 second back closes more", OverlayStack.length===0);

  // S12: _ovReregister 就地替换同名弹层（复用 history 条目，消除关后即开竞态）
  reset(); let s12oldClose=0;
  _ovRegister('ov-block-review', null, {onClose:()=>{s12oldClose++;}});   // 建档提示
  ok("S12 initial register (count=1)", OverlayStack.length===1 && history._stack.length===2);
  _ovReregister('ov-block-review', null, {onClose:()=>{}});   // 建档完成→原地换成复核弹层
  ok("S12 reregister replaces in place (no count change)", OverlayStack.length===1 && OverlayStack[0].id==='ov-block-review' && s12oldClose===1 && history._stack.length===2);
  history.back(); await drain();
  ok("S12 back closes replaced overlay", OverlayStack.length===0 && history._stack.length===1);
  // S12b: 顶层非同名弹层 → 退化为普通压栈
  reset(); _ovRegister('ov-tool', null, {});
  _ovReregister('ov-block-review', null, {});
  ok("S12b reregister falls back to push when top differs", OverlayStack.length===2 && _ovTop().id==='ov-block-review' && history._stack.length===3);

  console.log(__fails===0 ? "ALL_PASS" : ("HAS_FAIL("+__fails+")"));
  process.exit(__fails===0?0:1);
})();
"""

with open(OUT,"w",encoding="utf-8") as f:
    f.write(harness)

r = subprocess.run([NODE, OUT], capture_output=True, text=True)
print(r.stdout)
if r.stderr: print("STDERR:", r.stderr[:2000])
sys.exit_check = r.returncode
import sys
sys.exit(sys.exit_check)
