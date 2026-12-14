// Local integration smoke test. Requires npm run stage and npm run build. No network feeds or API keys.
import { spawn, spawnSync } from "node:child_process";
import { createInterface } from "node:readline";
import { createRequire } from "node:module";
import { randomBytes } from "node:crypto";
import { mkdtempSync } from "node:fs";
import { resolve, join } from "node:path";
import { once } from "node:events";
import assert from "node:assert/strict";
import { preview } from "vite";
import { stagedRuntime } from "./python.mjs";

const root=process.cwd(), {python,env,engine}=stagedRuntime(root);
const data=mkdtempSync(resolve("build","news-ui-"));
const token=randomBytes(32).toString("hex");
const puppeteer=createRequire(import.meta.url)(join(env.AIGC_MOTION_MODULES,"puppeteer-core"));
const fixture=spawnSync(python,["-c",String.raw`
import sys, time
from pathlib import Path
sys.path.insert(0,'backend')
from media_catalog import Store
from news_sources import FEEDS
store=Store(Path(sys.argv[1]))
item=dict(title="北港新线通车，通勤时间会缩短吗？",summary="测试用虚构事件。北港公布了试运行安排。",host="example.org",
          id="local",revision="s1",published=time.time(),url="https://example.org/news")
store.save("feeds",FEEDS[0],dict(items=[item],last=time.time()))
`,data],{env});
assert.equal(fixture.status,0,fixture.stderr?.toString());
const service=spawn(python,["-u","backend/server.py","--engine",engine,"--data",data,"--workspace",join(data,"projects")],
  {env:{...env,STUDIO_TOKEN:token},stdio:["pipe","pipe","inherit"]});
let browser,web;
try {
  const [line]=await once(createInterface({input:service.stdout}),"line");
  const port=JSON.parse(line).port;
  web=await preview({configFile:false,preview:{host:"127.0.0.1",port:0,proxy:{"/api":{
    target:"http://127.0.0.1:"+port,headers:{Authorization:"Bearer "+token}
  }}}});
  browser=await puppeteer.launch({executablePath:env.AIGC_BROWSER_PATH,headless:true,pipe:true});
  const page=await browser.newPage();
  const errors=[];
  page.on("pageerror",e=>errors.push(e.message));
  page.on("response",r=>{if(r.status()>=400)errors.push(r.status()+" "+new URL(r.url()).pathname);});
  await page.setViewport({width:1320,height:840});
  await page.evaluateOnNewDocument(()=>localStorage.setItem("studio-language","zh-CN"));
  await page.goto(web.resolvedUrls.local[0]);
  const click=async selector=>{await page.waitForSelector(selector,{visible:true,timeout:14000});await page.click(selector);};
  const capture=async name=>page.screenshot({path:resolve("build","news-"+name+".png")});
  try {
    await click(".desk-tab");
    await page.waitForSelector(".desk-inspector textarea");
    await capture("topics");
    await click(".desk-inspector .button.primary");
    await page.waitForSelector(".brief-panel",{visible:true});
    await click(".brief-panel summary");
    await capture("brief");
    await click(".desk-tab:nth-child(2)");
    await click(".desk-sidebar button:nth-child(3)");
    await page.type(".desk-wide textarea","地铁首班车已出发");
    await page.type(".desk-wide label input","北港交通 · 12月14日");
    await click(".desk-wide .primary");
    await page.waitForSelector(".desk-poster");
    await page.waitForFunction(()=>document.querySelector(".desk-poster")?.naturalWidth>0);
    await capture("media");
    await page.select(".desk-review select","approved");
    assert.equal(await page.$eval(".desk-review .button", el=>el.disabled),true);
    await page.type(".desk-review textarea","自制资料卡");
    await click(".desk-review .button");
    await page.waitForFunction(()=>!document.querySelector(".desk-review")?.open);
    const api=async (route,body)=>{
      const res=await fetch("http://127.0.0.1:"+port+"/api"+route,{
        method:body?"POST":"GET",headers:{Authorization:"Bearer "+token,"Content-Type":"application/json"},
        body:body?JSON.stringify(body):undefined
      });
      const json=await res.json();
      assert.ok(res.ok,json.error);
      return json;
    };
    const project="/projects/"+encodeURIComponent((await api("/projects"))[0].id);
    await api(project+"/save",{kind:"script",expected_hash:"",value:{segments:[
      {index:1,content:"测试铁路",visualizer:"image",estimated_duration:4},
      {index:2,content:"地铁首班车已出发",visualizer:"image",estimated_duration:5}
    ]}});
    await page.reload();
    await page.waitForFunction(()=>Array.from(document.querySelectorAll(".project-workspace button"))
      .some(button=>button.innerText.trim()==="智能素材库" && !button.disabled));
    await page.evaluate(()=>Array.from(document.querySelectorAll(".project-workspace button"))
      .find(button=>button.innerText.trim()==="智能素材库").click());
    await page.waitForSelector(".desk-sidebar select");
    await page.select(".desk-sidebar select","2");
    await page.waitForSelector(".desk-inspector .button.primary");
    await capture("apply");
    await click(".desk-inspector .button.primary");
    await page.waitForSelector(".desk-surface",{hidden:true,timeout:12000});
    const result=await api(project);
    assert.equal(result.segments[1].binding.role,"card");
    assert.ok(!result.segments[0].binding);
    const stale=await fetch("http://127.0.0.1:"+port+"/api"+project+"/release-media", {
      method:"POST",headers:{Authorization:"Bearer "+token,"Content-Type":"application/json"},
      body:JSON.stringify({index:2,revision:"stale"}),
    });
    assert.equal(stale.status,409);
    assert.ok((await api(project)).segments[1].binding);
    assert.deepEqual(errors,[]);
    console.log("News desk → project → brief → source card → approval → segment 2 passed");
  } catch(e) {
    await capture("failure");
    console.error(errors,await page.evaluate(()=>document.body.innerText.slice(0,600)));
    throw e;
  }
} finally {
  await browser?.close();
  web?.httpServer.close();
  service.stdin.end("shutdown\n");
}
