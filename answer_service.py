# -*- coding: utf-8 -*-
"""OCS AI 答题桥接服务 - 日志增强版
保留原服务全部端点（配置页/config/current/models/select/search/health），
新增：/report 接收每题答题明细，黑窗口实时打印 + 写 log 文件；交卷输出得分/满分。
"""
import json, os, sys, re, urllib.request, urllib.parse, threading, datetime, webbrowser

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(APP_DIR, "config.json")
LOG_DIR = os.path.join(APP_DIR, "log")
LOG_FILE = os.path.join(LOG_DIR, "answer_detail.log")
DIAG_FILE = os.path.join(LOG_DIR, "diag_dom.log")
CRAWL_FILE = os.path.join(LOG_DIR, "crawl_raw.jsonl")   # 采集明细：一行一题，按(卷,题干)去重
BANK_FILE  = os.path.join(APP_DIR, "题库.json")          # 独立题库文件：题干->答案，脚本与服务共用
os.makedirs(LOG_DIR, exist_ok=True)

DEFAULT_CFG = {
    "base_url": "https://api.deepseek.com/v1",
    "api_key": "",
    "model": "deepseek-chat",
    "port": 38987,
    "max_tokens": 2000,
}

SYSTEM_PROMPT = """你是网课答题助手。根据题目和选项给出正确答案。
严格只输出一个 JSON 对象，不要输出任何其它文字、不要 markdown 代码块：
{"answer":"<答案>","analysis":"<一句话理由>"}
规则：
- 单选题 answer 为一个选项字母，如 "B"。
- 多选题 answer 为多个字母连写，如 "ABD"。
- 判断题 answer 为 "正确" 或 "错误"。
- 填空题 answer 为要填入的文本本身。
- analysis 不超过 40 字。"""

_cfg_lock = threading.Lock()
_log_lock = threading.Lock()

# ===== 采集数据（题库补全）内存索引 + 落盘 =====
_collect_lock = threading.RLock()
_COLLECT_INDEX = {}        # "paper|题干norm" -> record（题号每卷重置且多题同号，不可作键）
_COLLECT_META = {"updatedAt": ""}

def norm_key(s):
    """题干规范化去重键：与答题脚本 collectKey 完全一致。
    先按带空格的选项标志切开尾巴（" A xxx B xxx" / "() A 对 B 错"），再去空格与标点规范。"""
    x = str(s or "")
    m = re.search(r"\s+[A-D][\.．、]?\s+[\u4e00-\u9fff0-9（(\"“]", x)
    if m and re.search(r"\s+[A-D][\.．、]?\s+", x[m.end():]):
        x = x[:m.start()]
    x = re.sub(r"\s+", "", x)
    for a, b in [("（","("),("）",")"),("，",","),("。","."),("、",","),
                 ("：",":"),("；",";"),("？","?"),("！","!")]:
        x = x.replace(a, b)
    return x.lower()

def collect_key(rec):
    q = norm_key(rec.get("question"))
    # 题干为空时退回旧题号键，避免脏数据互相覆盖
    return "%s|%s" % (rec.get("paper") or "default", q or ("qno:" + str(rec.get("qno"))))

def load_collect():
    """启动时读回 crawl_raw.jsonl，支持断点续采与去重更新（按题干规范化键）。"""
    n = 0
    try:
        with open(CRAWL_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                _COLLECT_INDEX[collect_key(r)] = r
                n += 1
    except FileNotFoundError:
        pass
    except Exception as e:
        print("[采集] 读取 crawl_raw.jsonl 失败: %s" % e, flush=True)
    return n

def save_collect_file():
    with _collect_lock:
        items = sorted(_COLLECT_INDEX.values(),
                       key=lambda r: (str(r.get("paper") or ""), str(r.get("qtype") or ""), norm_key(r.get("question"))))
        tmp = CRAWL_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for r in items:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, CRAWL_FILE)

def collect_upsert(rec):
    """单条采集入库；同一(卷,题干)覆盖更新，不因题号变化而重复或漏采。"""
    rec["paper"] = rec.get("paper") or "default"
    key = collect_key(rec)
    with _collect_lock:
        _COLLECT_INDEX[key] = rec
        _COLLECT_META["updatedAt"] = ts()
        save_collect_file()
        total = len(_COLLECT_INDEX)
    return total

def collect_progress(paper=""):
    with _collect_lock:
        items = list(_COLLECT_INDEX.values())
    if paper:
        items = [r for r in items if (r.get("paper") or "") == paper]
    no_opts = sum(1 for r in items if not r.get("options"))
    no_ana = sum(1 for r in items if not r.get("analysis"))
    no_ans = sum(1 for r in items if not r.get("answer"))
    qnos = sorted(int(r.get("qno") or 0) for r in items)
    # done 用题干规范键（题号每卷重置不可靠）；同时保留 qnos 供界面显示范围
    done = [norm_key(r.get("question")) for r in items if norm_key(r.get("question"))]
    return {
        "total": len(items),
        "all": len(_COLLECT_INDEX),
        "paper": paper,
        "noOptions": no_opts,
        "noAnalysis": no_ana,
        "noAnswer": no_ans,
        "minQno": qnos[0] if qnos else None,
        "maxQno": qnos[-1] if qnos else None,
        "done": done,
        "doneQnos": qnos,
        "updatedAt": _COLLECT_META.get("updatedAt", ""),
        "file": CRAWL_FILE,
    }

def load_cfg():
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            d = json.load(f)
        c = dict(DEFAULT_CFG); c.update(d); return c
    except Exception:
        return dict(DEFAULT_CFG)

def save_cfg(d):
    with _cfg_lock:
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)

def clean_question(s):
    """截掉题面里混入的答题导航栏（显示答案/上一题/题号列表等），只留题干+选项。"""
    s = str(s or "")
    mark = re.search(r"显示答案|上一题|下一题|只看已标记|当前题目", s)
    if mark:
        s = s[:mark.start()]
    s = re.sub(r"\s+", " ", s).strip()
    return s

def ts():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def log_line(line, also_file=True):
    """黑窗口打印 + 写日志文件。"""
    s = "[%s] %s" % (ts(), line)
    try:
        print(s, flush=True)
    except Exception:
        pass
    if also_file:
        with _log_lock:
            try:
                with open(LOG_FILE, "a", encoding="utf-8") as f:
                    f.write(s + "\n")
            except Exception as e:
                try: print("[LOG-ERR] %s" % e, flush=True)
                except Exception: pass

def extract_answer(content):
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", content, re.S)
    if not m:
        m = re.search(r"\{[^{}]*\}", content, re.S)
    if m:
        try:
            obj = json.loads(m.group(1))
            return str(obj.get("answer", "")).strip(), str(obj.get("analysis", "")).strip()
        except Exception:
            pass
    m = re.search(r"(?:答案|answer)\s*[:：]\s*([A-Za-z\u4e00-\u9fa5]{1,12})", content)
    if m: return m.group(1).strip(), ""
    m = re.match(r"^\s*([A-Da-d]{2,6})\s*$", content.strip())
    if m: return m.group(1).upper(), ""
    m = re.search(r"(?<![A-Za-z])([A-Da-d])(?![A-Za-z])", content)
    if m: return m.group(1).upper(), ""
    return content.strip(), ""

def fetch_models(cfg):
    try:
        url = cfg["base_url"].rstrip("/") + "/models"
        req = urllib.request.Request(url, headers={"Authorization": "Bearer " + cfg.get("api_key", "")})
        with urllib.request.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        return [x.get("id") for x in d.get("data", []) if x.get("id")]
    except Exception:
        return []

def do_answer(title, options, qtype, cfg, model=None):
    model = model or cfg.get("model")
    user = "题型：" + (qtype or "自动判断") + "\n题目：" + (title or "") + "\n选项：\n" + (options or "（无）")
    body = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}],
        "max_tokens": int(cfg.get("max_tokens", 2000)),
    }).encode("utf-8")
    req = urllib.request.Request(
        cfg["base_url"].rstrip("/") + "/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + cfg.get("api_key", "")},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        d = json.loads(r.read().decode("utf-8", "replace"))
    content = d["choices"][0]["message"]["content"]
    ans, analysis = extract_answer(content)
    return ans, analysis, model

# ===== 本地题库优先（同目录 题库.json，边刷边自动追加） =====
import difflib as _dl
_bank_cache = {"mtime": None, "list": [], "idx": {}}
_bank_lock = threading.RLock()
def _bnorm(s):
    s = str(s or "").lower()
    s = re.sub(r"[\s\(\)（）\.。,，、;；:：\?？!！\"'“”‘’\-_—]+", "", s)
    return s
def _jnorm(s):
    t = _bnorm(s)
    if t in ("对", "正确", "是", "√", "true", "t"): return "T"
    if t in ("错", "错误", "否", "×", "false", "f"): return "F"
    return t
def load_bank():
    try:
        mt = os.path.getmtime(BANK_FILE)
    except Exception:
        return _bank_cache
    if _bank_cache["mtime"] == mt:
        return _bank_cache
    try:
        with open(BANK_FILE, encoding="utf-8") as f:
            arr = json.load(f)
    except Exception as e:
        log_line("题库加载失败: %s" % e)
        return _bank_cache
    lst = []; idx = {}
    if isinstance(arr, dict):
        # 独立题库.json：扁平「题干 -> 答案」
        for q, a in arr.items():
            nq = _bnorm(q)
            if not nq: continue
            rec = {"nq": nq, "type": "", "answer": str(a or "").strip(), "options": []}
            lst.append(rec)
            idx.setdefault(nq, []).append(rec)
    elif isinstance(arr, list):
        # 兼容旧版数组题库（stem/options/type/answer）
        for r in arr:
            stem = str(r.get("stem") or "")
            nq = _bnorm(stem)
            if not nq: continue
            opts = r.get("options") or []
            po = []
            for o in opts:
                if isinstance(o, (list, tuple)) and len(o) >= 2: po.append((str(o[0]).upper(), str(o[1])))
                elif isinstance(o, str): po.append((chr(65 + len(po)), o))
            rec = {"nq": nq, "type": r.get("type") or "", "answer": str(r.get("answer") or "").strip(), "options": po}
            lst.append(rec)
            idx.setdefault(nq, []).append(rec)
    _bank_cache.update({"mtime": mt, "list": lst, "idx": idx})
    log_line("题库已加载 %d 题（%s）" % (len(lst), os.path.basename(BANK_FILE)))
    return _bank_cache

def norm_answer(ans):
    a = str(ans or "").replace("&nbsp;", " ").strip()
    t = _jnorm(a)
    if t in ("T", "F"):
        return "对" if t == "T" else "错"
    letters = "".join(sorted(set(c.upper() for c in a if c.isascii() and c.isalpha())))
    if letters and re.fullmatch(r"[A-Ha-h\s,、\.]+", a):
        return letters
    return a

def bank_all():
    try:
        with open(BANK_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def bank_upsert(question, answer):
    """把采集到的新题/更正答案实时写回独立题库.json。"""
    q = re.sub(r"\s+", " ", str(question or "")).strip()
    a = norm_answer(answer)
    if not q or not a: return False
    with _bank_lock:
        try:
            with open(BANK_FILE, encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict): data = {}
        except Exception:
            data = {}
        nq = _bnorm(q)
        hit = next((k for k in data if _bnorm(k) == nq), None)
        key = hit or q
        old = str(data.get(key, ""))
        if old and norm_answer(old) != a:
            log_line("[题库] 更正答案: %s | %s → %s" % (q[:60], old, a))
        elif key in data and norm_answer(old) == a:
            return False
        data[key] = a
        tmp = BANK_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, BANK_FILE)
        _bank_cache["mtime"] = None
        return True
def parse_opts(s):
    out = []
    for line in str(s or "").splitlines():
        t = line.strip()
        if not t: continue
        m = re.match(r"^([A-Ha-h])\s*[\.、\:：\)）]\s*(.+)$", t)
        if m: out.append((m.group(1).upper(), m.group(2).strip()))
        else: out.append((chr(65 + len(out)), t))
    return out
def bank_lookup(title, options, qtype):
    b = load_bank()
    nq = _bnorm(title)
    if not nq: return ""
    recs = b["idx"].get(nq)
    rec = recs[0] if recs else None
    if rec is None:
        best = None; bs = 0.0
        for r in b["list"]:
            sc = _dl.SequenceMatcher(None, nq, r["nq"]).ratio()
            if sc > bs: bs = sc; best = r
        if best is not None and bs >= 0.9: rec = best
    if rec is None: return ""
    ans = rec["answer"]
    if not ans: return ""
    if rec["type"] in ("essay", "fill"): return ans
    opts = parse_opts(options)
    if not opts: return ""
    bo = rec["options"]
    isj = rec["type"] == "judge" or (len(bo) == 2 and all(_jnorm(t) in ("T", "F") for _, t in bo)) \
          or (len(opts) == 2 and all(_jnorm(t) in ("T", "F") for _, t in opts))
    if not bo:
        # 扁平题库只存「题干->答案」，先按答案文本反查当前选项字母
        na_j, na_b = _jnorm(ans), _bnorm(ans)
        for lab, ot in opts:
            if _jnorm(ot) == na_j or (na_j not in ("T", "F") and _bnorm(ot) == na_b):
                return lab
        if len(opts) == 2 and na_j in ("T", "F"):
            return opts[0][0] if na_j == "T" else opts[1][0]
        return ans
    letters = [c for c in ans if c.isascii() and c.isalpha()]
    if not letters: return ans
    picked = []
    for c in letters:
        i = ord(c.upper()) - 65
        if i < 0 or i >= len(bo): return ""
        btxt = _jnorm(bo[i][1]) if isj else _bnorm(bo[i][1])
        hit = None
        for lab, ot in opts:
            if (_jnorm(ot) if isj else _bnorm(ot)) == btxt: hit = lab; break
        if hit is None and not isj:
            for lab, ot in opts:
                if btxt and (btxt in _bnorm(ot) or _bnorm(ot) in btxt): hit = lab; break
        if hit is None and not isj:
            best = None; bs2 = 0.0
            for lab, ot in opts:
                sc = _dl.SequenceMatcher(None, btxt, _bnorm(ot)).ratio()
                if sc > bs2: bs2 = sc; best = lab
            if best is not None and bs2 >= 0.72: hit = best
        if hit is None and len(bo) == len(opts) and len(letters) == 1 and i < len(opts):
            hit = opts[i][0]
        if hit is None: return ""
        picked.append(hit)
    return "".join(dict.fromkeys(picked))

PAGE = r'''<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>OCS AI 答题 · 配置</title>
<style>*{box-sizing:border-box}body{margin:0;font:14px/1.6 -apple-system,"Microsoft YaHei",sans-serif;background:#f6f7f9;color:#222}.wrap{max-width:720px;margin:0 auto;padding:24px 18px 60px}h1{font-size:20px;margin:0 0 4px}.sub{color:#888;font-size:12px;margin-bottom:20px}.card{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:18px;margin-bottom:16px}.card h2{font-size:14px;margin:0 0 12px;color:#333}label{display:block;font-size:12px;color:#666;margin:10px 0 4px}input[type=text],input[type=password]{width:100%;padding:9px 11px;border:1px solid #d5d8de;border-radius:8px;font-size:13px;outline:none}input:focus{border-color:#4f7cff}button{cursor:pointer;border:0;border-radius:8px;padding:9px 14px;font-size:13px}.btn{background:#4f7cff;color:#fff}.btn:hover{background:#3d68e8}.btn2{background:#eef2ff;color:#3355cc}.btn2:hover{background:#e0e8ff}.preset{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}.preset button{background:#f1f3f6;color:#444;font-size:12px;padding:6px 11px}.status{display:inline-block;width:8px;height:8px;border-radius:50%;background:#22c55e;margin-right:6px}.off{background:#ef4444}.msg{font-size:12px;margin-top:10px;color:#555;min-height:16px}.models{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:8px;margin-top:10px;max-height:320px;overflow:auto}.model{padding:8px 10px;border:1px solid #e5e7eb;border-radius:8px;background:#fff;text-align:left;font-size:12px;word-break:break-all}.model.on{border-color:#4f7cff;background:#eef2ff;color:#2b4fd0}.cur{margin-top:10px;font-size:13px;color:#333}.cur b{color:#4f7cff}.small{font-size:11px;color:#999}</style></head><body><div class="wrap">
<h1>OCS AI 答题 · 配置（日志增强版）</h1><div class="sub"><span class="status" id="dot"></span><span id="svc">服务状态检测中…</span></div>
<div class="card"><h2>1. 模型接口</h2><label>API 地址</label><input type="text" id="base" placeholder="https://api.deepseek.com/v1"><label>API Key</label><input type="password" id="key" placeholder="sk-..."><div class="preset"><button onclick="preset('https://api.deepseek.com/v1','deepseek-chat')">DeepSeek 官方</button><button onclick="preset('http://127.0.0.1:8326/v1','workbuddy-ai/auto')">本机 dsh 网关</button></div><label>默认模型</label><input type="text" id="defmodel" placeholder="deepseek-chat"><div class="preset"><button class="btn" onclick="saveCfg()">保存配置</button></div><div class="msg" id="cfgmsg"></div></div>
<div class="card"><h2>2. 选模型</h2><div class="cur">当前模型：<b id="curmodel">-</b></div><label>过滤</label><input type="text" id="filter" placeholder="输入过滤" oninput="renderModels()"><div class="models" id="models"></div><div class="msg" id="modelmsg"></div></div>
<div class="card"><h2>3. 测试答题</h2><label>题目</label><input type="text" id="q" value="下列哪个是中国的首都？"><label>选项</label><input type="text" id="o" value="A.上海&#10;B.北京&#10;C.广州"><button class="btn2" onclick="testAsk()">测试</button><div class="msg" id="testmsg"></div></div>
<div class="card"><h2>4. 答题日志</h2><div class="small">黑窗口实时打印 + 文件 log\answer_detail.log（服务目录内）</div><div class="msg" id="loginfo"></div><button class="btn2" onclick="loadReport()">刷新明细</button><pre id="report" style="font-size:11px;max-height:300px;overflow:auto"></pre></div>
<div class="card"><h2>5. 题库采集进度</h2><div class="small">刷一题自动爬一题：完整明细落盘 log\crawl_raw.jsonl，题库「题干→答案」实时写入 题库.json（按卷+题干去重）</div><div class="cur" id="collectinfo">读取中…</div><button class="btn2" onclick="loadCollect()">刷新采集进度</button><div class="msg" id="collectmsg"></div></div>
</div><script>
var ALL=[];function j(u,o){return fetch(u,o).then(r=>r.json())}
function loadCfg(){j('/config').then(d=>{document.getElementById('base').value=d.base_url||'';document.getElementById('key').value=d.api_key||'';document.getElementById('defmodel').value=d.model||'';loadCur();loadModels();})}
function preset(b,m){document.getElementById('base').value=b;document.getElementById('defmodel').value=m;if(b.indexOf('8326')>=0)document.getElementById('key').value='dsh';}
function saveCfg(){var d={base_url:document.getElementById('base').value.trim(),api_key:document.getElementById('key').value.trim(),model:document.getElementById('defmodel').value.trim()};j('/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)}).then(r=>{document.getElementById('cfgmsg').textContent='已保存';loadModels();});}
function loadCur(){j('/current').then(d=>{document.getElementById('curmodel').textContent=d.model||'-'})}
function loadModels(){document.getElementById('modelmsg').textContent='拉取中…';j('/models?refresh=1').then(d=>{ALL=d.models||[];document.getElementById('modelmsg').textContent=ALL.length?('共 '+ALL.length+' 个模型'):'未拉到模型';renderModels();}).catch(()=>{document.getElementById('modelmsg').textContent='拉取失败'})}
function renderModels(){var f=(document.getElementById('filter').value||'').toLowerCase(),box=document.getElementById('models');box.innerHTML='';ALL.filter(x=>x.toLowerCase().indexOf(f)>=0).forEach(m=>{var b=document.createElement('button');b.className='model';b.textContent=m;b.onclick=()=>j('/select',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({model:m})}).then(()=>{loadCur();renderModels();});box.appendChild(b);});}
function testAsk(){document.getElementById('testmsg').textContent='答题中…';var d={title:document.getElementById('q').value,options:document.getElementById('o').value,type:'single'};j('/search',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(d)}).then(r=>{document.getElementById('testmsg').textContent=r.code===1?('答案：'+r.answer+'　模型：'+r.model+'　理由：'+(r.analysis||'')):('失败：'+(r.msg||''));});}
function loadReport(){j('/report').then(d=>{document.getElementById('loginfo').textContent=d.total!==undefined?('已记录 '+d.total+' 题'+(d.score!==undefined?('　得分 '+d.score+'/'+d.full):'')):'暂无';document.getElementById('report').textContent=(d.records||[]).map(function(x){var q=(x.question||'').split(/显示答案|上一题|下一题|只看已标记|当前题目/)[0].replace(/\s+/g,' ').trim();return 'Q'+x.qno+' ['+x.qtype+'] '+(x.source||'')+'\n题：'+q+'\n选项：'+x.options+'\n我选：'+x.chosen+'　正确答案：'+x.answer+'\n';}).join('\n');});}
function loadCollect(){j('/collect').then(d=>{document.getElementById('collectinfo').textContent='已采 '+d.total+' 题　缺选项 '+d.noOptions+' · 缺解析 '+d.noAnalysis+' · 缺答案 '+d.noAnswer+(d.minQno!==null?('　题号 '+d.minQno+'~'+d.maxQno):'');document.getElementById('collectmsg').textContent=d.updatedAt?('最后更新 '+d.updatedAt+'　'+d.file):'';}).catch(()=>{document.getElementById('collectmsg').textContent='读取失败';});}
j('/health').then(()=>{document.getElementById('svc').textContent='服务运行中 · http://127.0.0.1:38987/'}).catch(()=>{document.getElementById('dot').className='status off';document.getElementById('svc').textContent='服务未响应'});loadCfg();loadReport();loadCollect();
</script></body></html>'''

# 答题明细记录（内存 + 文件）
_records = []
_score = {"score": None, "full": None}

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"   # 复用连接，避免大量 CloseWait 堆积
    MAX_BODY = 64 * 1024            # 单请求体上限 64KB
    MAX_RECORDS = 2000              # 明细记录上限，防止内存/回读无限膨胀
    def log_message(self, fmt, *args):
        # 故意不输出：每个HTTP请求都写stderr会让黑窗口缓冲区爆掉，
        # 所有请求线程卡在写日志上，/health 也随之超时（反复卡死真因）。
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(200, "{}")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif path == "/health":
            self._send(200, {"ok": True, "service": "ocs-ai-bridge-log"})
        elif path == "/config":
            c = load_cfg()
            self._send(200, {"base_url": c["base_url"], "api_key": c["api_key"], "model": c["model"]})
        elif path == "/current":
            self._send(200, {"model": load_cfg()["model"]})
        elif path == "/models":
            self._send(200, {"models": fetch_models(load_cfg())})
        elif path == "/report":
            self._send(200, {"total": len(_records), "records": _records[-500:], "score": _score["score"], "full": _score["full"]})
        elif path == "/collect":
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            paper = (qs.get("paper") or [""])[0]
            self._send(200, collect_progress(paper))
        elif path == "/bank":
            self._send(200, bank_all())
        elif path == "/search":
            self._send(200, {"code": 1, "question": "connectivity-test", "answer": "A", "analysis": "", "model": "stub"})
        elif path == "/log":
            try:
                with open(LOG_FILE, encoding="utf-8") as f:
                    txt = f.read()
            except Exception:
                txt = ""
            self._send(200, txt, "text/plain; charset=utf-8")
        else:
            self._send(404, {"code": 0, "msg": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n > self.MAX_BODY:
                self._send(413, {"code": 0, "msg": "body too large"}); return
            d = json.loads(self.rfile.read(n).decode("utf-8", "replace")) if n else {}
        except Exception:
            d = {}
        if path == "/config":
            c = load_cfg()
            for k in ("base_url", "api_key", "model"):
                if k in d: c[k] = d[k]
            save_cfg(c)
            log_line("配置已更新 model=%s base_url=%s" % (c["model"], c["base_url"]))
            self._send(200, {"ok": True})
        elif path == "/select":
            c = load_cfg()
            if d.get("model"): c["model"] = d["model"]; save_cfg(c)
            log_line("切换模型 -> %s" % c["model"])
            self._send(200, {"ok": True, "model": c["model"]})
        elif path == "/search":
            cfg = load_cfg()
            if not cfg.get("api_key") and "8326" not in cfg.get("base_url", ""):
                self._send(200, {"code": 0, "msg": "未配置 API Key，请在网页里填写"})
                return
            try:
                hit = bank_lookup(d.get("title", ""), d.get("options", ""), d.get("type", ""))
                if hit:
                    log_line("题库命中 | 题目=%s | 答案=%s" % (str(d.get("title", ""))[:60], hit))
                    self._send(200, {"code": 1, "answer": hit, "analysis": "本地题库命中", "model": "bank"})
                    return
                ans, analysis, model = do_answer(d.get("title", ""), d.get("options", ""), d.get("type", ""), cfg, d.get("model"))
                log_line("AI兜底 | 题目=%s | 答案=%s | 模型=%s | 理由=%s" % (d.get("title", "")[:60], ans, model, analysis[:40]))
                self._send(200, {"code": 1, "answer": ans, "analysis": analysis, "model": model})
            except Exception as e:
                log_line("AI兜底失败: %s" % e)
                self._send(200, {"code": 0, "msg": str(e)})
        elif path == "/report":
            rec = dict(d)
            rec["question"] = clean_question(rec.get("question", ""))
            rec.setdefault("time", ts())
            _records.append(rec)
            if len(_records) > self.MAX_RECORDS:
                del _records[:-self.MAX_RECORDS]
            qno = rec.get("qno", "?"); qt = rec.get("qtype", "")
            log_line("=" * 60)
            log_line("Q%s [%s] 来源=%s" % (qno, qt, rec.get("source", "")))
            log_line("题目: %s" % rec.get("question", ""))
            log_line("选项: %s" % rec.get("options", ""))
            log_line("我选: %s  |  正确答案: %s  |  判定: %s" % (rec.get("chosen", ""), rec.get("answer", ""), rec.get("correct", "?")))
            self._send(200, {"ok": True, "total": len(_records)})
        elif path == "/collect":
            # 脚本采集模式上报：一条一题，按(卷,题干)去重更新（题号仅作显示，不作键）
            qno = d.get("qno")
            q = str(d.get("question") or "").strip()
            if not q:
                self._send(400, {"ok": False, "msg": "question required"}); return
            opts = d.get("options") or []
            if isinstance(opts, str):
                opts = [x for x in opts.split("\n") if x.strip()]
            opts = [re.sub(r"\s+", " ", str(x)).strip() for x in opts if str(x).strip()]
            rec = {
                "paper": d.get("paper") or "default",
                "qno": qno,
                "qtype": d.get("qtype", ""),
                "question": re.sub(r"\s+", " ", q),
                "options": opts,
                "answer": str(d.get("answer") or "").replace("&nbsp;", " ").strip(),
                "analysis": str(d.get("analysis") or "").strip(),
                "pageUrl": d.get("pageUrl", ""),
                "ts": d.get("ts") or ts(),
                "savedAt": ts(),
            }
            total = collect_upsert(rec)
            if rec["answer"]:
                bank_upsert(rec["question"], rec["answer"])
            with _collect_lock:
                no_opts = sum(1 for r in _COLLECT_INDEX.values() if not r.get("options"))
            log_line("[采集] Q%s [%s] 选项=%d 答案=%s 解析=%s | 已采 %d 题，缺选项 %d"
                     % (rec["qno"], rec["qtype"], len(opts), rec["answer"] or "-",
                        "有" if rec["analysis"] else "无", total, no_opts))
            self._send(200, {"ok": True, "total": total, "noOptions": no_opts})
        elif path == "/bank/upsert":
            q = str(d.get("question") or "").strip()
            a = str(d.get("answer") or "").strip()
            changed = bank_upsert(q, a)
            self._send(200, {"ok": True, "changed": changed})
        elif path == "/diag":
            # 接收脚本上报的填空题真实DOM结构，落盘取证用
            try:
                with open(DIAG_FILE, "a", encoding="utf-8") as f:
                    f.write("[%s] %s\n" % (ts(), json.dumps(d, ensure_ascii=False)))
            except Exception:
                pass
            log_line("[DIAG] 收到DOM诊断 qno=%s" % d.get("qno", "?"))
            self._send(200, {"ok": True})
        elif path == "/score":
            _score["score"] = d.get("score"); _score["full"] = d.get("full")
            log_line("#" * 60)
            log_line("交卷得分: %s / %s" % (_score["score"], _score["full"]))
            log_line("#" * 60)
            self._send(200, {"ok": True})
        else:
            self._send(404, {"code": 0, "msg": "not found"})

def main():
    # 黑窗口中文正常显示（配合启动脚本 chcp 65001）
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    cfg = load_cfg()
    port = int(cfg.get("port", 38987))
    n_crawl = load_collect()
    log_line("OCS AI 答题桥接服务（日志增强版）启动: http://127.0.0.1:%d/" % port)
    log_line("配置文件: %s" % CFG_PATH)
    log_line("日志文件: %s" % LOG_FILE)
    log_line("采集文件: %s（已加载 %d 条）" % (CRAWL_FILE, n_crawl))
    log_line("题库文件: %s（已加载 %d 题）" % (BANK_FILE, len(bank_all())))
    log_line("关闭此窗口即停止服务")
    try:
        webbrowser.open("http://127.0.0.1:%d/" % port)
    except Exception:
        pass
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.serve_forever()

if __name__ == "__main__":
    main()
