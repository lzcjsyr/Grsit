/** Parse only YouTube video links. Never pass user-provided hosts or query strings to the iframe. */
export function parseYouTubeLink(input: string) {
  const value = input.trim();
  const valid = (id:string) => /^[A-Za-z0-9_-]{11}$/.test(id);
  if (valid(value)) return {id:value,start:0};
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password || url.port) return null;
    const host = url.hostname;
    const parts = url.pathname.split("/");
    let id = "";
    if (host === "youtu.be") id = parts[1];
    else if (["www.youtube.com","youtube.com","m.youtube.com","www.youtube-nocookie.com"].includes(host)) {
      if (parts[1] === "watch") id = url.searchParams.get("v") || "";
      else if (["embed","live","shorts"].includes(parts[1])) id = parts[2] || "";
    }
    if (!valid(id)) return null;
    const raw = url.searchParams.get("t") || url.searchParams.get("start") || "";
    const time = /^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?$/.exec(raw);
    const start = time ? Number(time[1]||0)*3600 + Number(time[2]||0)*60 + Number(time[3]||0) : 0;
    return {id, start: Math.min(86400,start)};
  } catch { return null; }
}

// A small bilingual vocabulary is available offline even when no writing model is configured.
const vocabulary: [string,string][] = [
  ["人形机器人","humanoid robot"], ["人工智能","artificial intelligence"], ["机器人","robot"],
  ["芯片","chip"], ["发布会","launch event"], ["发布","launch"], ["科技","technology"],
  ["工厂","factory"], ["演示","demo"], ["无人机","drone"], ["无人驾驶","self driving"],
  ["电动汽车","electric car"], ["特斯拉","Tesla"], ["英伟达","NVIDIA"], ["苹果公司","Apple"],
  ["华为","Huawei"], ["微软","Microsoft"], ["谷歌","Google"], ["阿里巴巴","Alibaba"],
  ["高铁","high speed rail"], ["地铁","metro"], ["铁路","railway"], ["列车","train"],
  ["通车","opening"], ["机场","airport"], ["航天","space"], ["火箭","rocket"],
  ["发射","launch"], ["卫星","satellite"], ["芯片制造","chip manufacturing"],
  ["记者会","press conference"], ["采访","interview"], ["现场","footage"],
  ["上海","Shanghai"], ["北京","Beijing"], ["香港","Hong Kong"], ["深圳","Shenzhen"],
];

export function searchIdeas(topic: string, segment: string, english = "") {
  const clean = (text:string) => text.replace(/[，、；。！：？,!?;:\n]/g," ").trim();
  const terms = (sentence:string) => {
    const pairs: [string,string][] = [];
    let rest = sentence;
    for (const pair of vocabulary) {
      if (!rest.includes(pair[0])) continue;
      pairs.push(pair);
      rest = rest.replaceAll(pair[0]," ");
    }
    return [...(rest.match(/[A-Za-z][\w.-]+/g) || []).map(s=>[s,s]),...pairs];
  };
  const local = terms(segment);
  const phrases = [...local,...terms(topic)];
  const unique = (strings:string[]) => [...new Set(strings.filter(Boolean))].slice(0,6).join(" ").slice(0,130);
  const subject = clean(topic).slice(0,32);
  const detail = local.length ? local.map(p=>p[0]) : [clean(segment).split(/\s+/)[0]?.slice(0,15)];
  return {
    segment: segment ? unique([subject,...detail.filter(x=>!subject.includes(x))]) : "",
    english: unique([english,...phrases.map(p=>p[1])]),
  };
}

export function matchLabels(text:string, narration:string) {
  if (!narration) return [];
  const title = text.toLowerCase();
  const label = searchIdeas("",narration);
  const english = label.english.split(" ").filter(s=>s.length>2 && title.includes(s.toLowerCase()));
  const common = new Set<string>();
  for (const token of narration.match(/[\u3400-\u9fff]{2,}/gu) || []) {
    for (let i=0;i<token.length-1;i++) {
      if (!title.includes(token.slice(i,i+2))) continue;
      let j=i+2;
      while (j<token.length && title.includes(token.slice(i,j+1))) j++;
      common.add(token.slice(i,j));
      i=j-1;
    }
  }
  return [...common,...english].slice(0,4);
}
