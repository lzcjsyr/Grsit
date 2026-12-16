import assert from "node:assert/strict";
import { test } from "node:test";
import { parseYouTubeLink, searchIdeas, matchLabels } from "../src/youtube.ts";
import { keyNeeds, keyProviders } from "../src/keys.ts";

test("video ID and timestamp are parsed without trusting unrelated hosts",()=>{
  const id="demoVideo01";
  assert.deepEqual(parseYouTubeLink("https://youtu.be/"+id+"?t=1m20s"),{id,start:80});
  assert.deepEqual(parseYouTubeLink("https://www.youtube.com/watch?v="+id+"&t=32"),{id,start:32});
  assert.deepEqual(parseYouTubeLink("https://youtube.com/shorts/"+id),{id,start:0});
  for (const url of ["https://youtube.com.example.org/watch?v="+id,"https://evil@youtube.com/shorts/"+id,
                     "file:///videos/"+id,"https://www.youtube.com/watch?v=bad",id+"/abc"]) {
    assert.equal(parseYouTubeLink(url),null);
  }
});

test("segment terms and bilingual topic hints are editable local suggestions",()=>{
  const ideas=searchIdeas("上海","地铁首班车已出发");
  assert.equal(ideas.segment,"上海 地铁");
  assert.equal(ideas.english,"metro Shanghai");
  assert.deepEqual(matchLabels("Shanghai metro service","地铁首班车已出发"),["metro"]);
  assert.deepEqual(matchLabels("上海地铁正式通车","地铁首班车已出发"),["地铁"]);
  assert.equal(searchIdeas("主题","", "North station").english,"North station");
});

test("YouTube has an optional credential independent of production",()=>{
  assert.equal(keyProviders.filter(p=>p.group==="media")[0].key,"YOUTUBE_API_KEY");
  assert.ok(!keyNeeds({}).some(need=>need.key==="YOUTUBE_API_KEY"));
});
