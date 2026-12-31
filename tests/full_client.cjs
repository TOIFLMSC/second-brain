const {chromium} = require("@playwright/test");
const assert = require("node:assert/strict");
const lines = require("node:readline").createInterface({input: process.stdin})[Symbol.asyncIterator]();
const read = async () => JSON.parse((await lines.next()).value);
function fsReadWorker(){
  return require("node:fs").readFileSync(require("node:path").join(process.env.PYTHONPATH.split(";")[0],"second_brain/portal/web/media-worker.js"));
}
async function main(){
 const fixture=await read();
 const browser=await chromium.launch({executablePath:process.env.SECOND_BRAIN_CHROME_PATH,args:["--disable-background-networking"]});
 try{
   const http=require("node:http");
   const worker=fsReadWorker();
   const server=http.createServer((request,response)=>{
     if(request.url!=="/media-worker.js"){response.writeHead(404);return response.end();}
     response.writeHead(200,{"Content-Type":"text/javascript","Cache-Control":"no-store"});
     response.end(worker);
   });
   await new Promise(resolve=>server.listen(0,"127.0.0.1",resolve));
   fixture.origin="http://127.0.0.1:"+server.address().port;
   const page=await browser.newPage({viewport:{width:1440,height:900}});
   const baseline=await browser.newPage({viewport:{width:1440,height:900},serviceWorkers:"block"});
   const fs=require("node:fs");
   const out=process.env.SB_SCREENSHOTS;
   const capture=async (tab, name)=>{
     await tab.evaluate(()=>document.fonts.ready);
     const bytes=await tab.screenshot({animations:"disabled"});
     if(out) fs.writeFileSync(out+"/"+name+".png",bytes);
     return bytes;
   };
   const paired=async (name)=>{
     await Promise.all([page.mouse.move(1,1), baseline.mouse.move(1,1)]);
     for(const [device,width,height] of [["pc",1440,900],["tablet",1024,768]]){
       const viewport={width,height};
       await baseline.setViewportSize(viewport);
       await page.setViewportSize(viewport);
       await Promise.all([page.waitForTimeout(250),baseline.waitForTimeout(250)]);
       const left=await capture(baseline,name+"-"+device+"-local");
       const right=await capture(page,name+"-"+device+"-domain");
       console.error(name,device,"equal",left.equals(right));
     }
   };
   const errors=[],assets=[];
   const confirm = async () => {
     const dialog = page.locator("dialog.portal-confirm");
     const code = fixture.codes.shift();
     await dialog.getByLabel("Код Google Authenticator").fill(code);
     await dialog.getByRole("button",{name:"Подтвердить",exact:true}).click();
   };
   let serial=Promise.resolve();
   page.setDefaultTimeout(10000);
   baseline.setDefaultTimeout(10000);
   page.on("pageerror",e=>errors.push(e.message));
   const wire=async (tab,local)=>tab.route("**/*",async route=>{
     const req=route.request();
     if(!req.url().startsWith(fixture.origin+"/"))return route.abort();
     const headers=await req.allHeaders();
     serial=serial.then(async()=>{
       process.stdout.write(JSON.stringify({local,url:req.url(),method:req.method(),headers,body:req.postData()||""})+"\n");
       const data=await read();
       if(data.binary) {
         data.body=Buffer.from(data.body,"base64");
         delete data.binary;
       }
       if(!local && req.url().includes("/assets/"))assets.push(req.url().split("/").pop());
       await route.fulfill(data);
     });
     return serial;
   });
   await wire(page,false);
   await wire(baseline,true);
   if(fixture.day) await baseline.clock.setFixedTime(new Date(Date.parse(fixture.day+"T00:00:00Z")+86400000));
   await baseline.goto(fixture.origin+"/");
   await baseline.locator("#main .inbox-list").waitFor();
   if(fixture.day) await page.clock.setFixedTime(new Date(Date.parse(fixture.day+"T00:00:00Z")+86400000));
   await page.goto(fixture.origin+"/");
   assert.equal(assets.length,0);
   await page.getByLabel("Логин").fill(fixture.login);
   await page.getByLabel("Пароль").fill(fixture.password);
   await page.getByLabel("Пароль").press("Enter");
   await page.getByLabel("Код Google Authenticator").fill(fixture.code);
   await page.getByRole("button",{name:"Продолжить"}).click();
   await page.getByLabel("PIN · 6 цифр").fill(fixture.pin);
   await page.locator("#main .inbox-list").waitFor();
   assert.equal(await page.locator(".tabs a").count(),7);
   assert.deepEqual(assets.sort(),["index-Cje5sxpW.js","index-JbPO3mnI.css"]);
   await page.evaluate(()=>document.activeElement.blur());
   await page.mouse.move(1,1);
   await baseline.evaluate(()=>document.activeElement.blur());
   if (fixture.batch) {
     const batch = async tab => {
       await tab.locator("[data-inbox-ready=true]").waitFor();
       await tab.locator(".inbox-list").getByText("Synthetic note 101",{exact:true}).click();
       await tab.locator("#batch-split-action").waitFor();
       await tab.getByText("Synthetic note 101",{exact:true}).first().waitFor();
     };
     await batch(baseline);
     await batch(page);
     await paired("batch");
     for (const tab of [baseline,page]) {
       await tab.setViewportSize({width:1440,height:900});
       await tab.locator("#batch-split-action").click();
       await tab.locator("#split-102").check();
       await tab.locator("#batch-preview-action").click();
       await tab.getByRole("button",{name:"Разделить пачку",exact:true}).waitFor().catch(async error=>{
         console.error("Preview", tab===page ? "domain" : "local", (await tab.locator("#main").innerText()).slice(-240));
         throw error;
       });
     }
     await paired("batch-preview");
     await page.getByRole("button",{name:"Разделить пачку",exact:true}).click();
     await confirm();
     await page.getByText("Открыть новую пачку",{exact:true}).waitFor();
     await page.getByText("Открыть новую пачку",{exact:true}).click();
     await page.getByText("Synthetic note 102",{exact:true}).first().waitFor();
     await page.evaluate(()=>window.dispatchEvent(new Event("pagehide")));
     await page.getByLabel("PIN · 6 цифр").waitFor();
     assert.equal(await page.locator("#main").count(),0);
     assert.deepEqual(errors,[]);
     return;
   }
   await paired("inbox");
   const research=async page=>{
   await page.locator(".tabs").getByText("Исследования").click();
   await page.getByText("Synthetic research",{exact:true}).first().waitFor();
   await page.getByLabel("Поиск в исследованиях").fill("Synthetic");
   await page.getByLabel("Поиск в исследованиях").press("Enter");
   await page.waitForTimeout(300);
   await page.getByText("Synthetic research",{exact:true}).first().waitFor();
   const tab = page.getByRole("tab",{name:/Search/});
   if (await tab.isVisible()) await tab.click();
   else await page.getByLabel("Все проекты").selectOption(fixture.project);
   await page.waitForTimeout(300);
   };
   await research(baseline);
   await research(page);
   await paired("board");
   const detail=async page=>{
   await page.getByText("Synthetic research",{exact:true}).first().click();
   await page.locator("#detail-title").waitFor();
   await page.getByText("Synthetic evidence",{exact:true}).first().waitFor();
   };
   await detail(baseline);
   await detail(page);
   assert.ok(await page.evaluate(()=>navigator.serviceWorker.controller));
   const video=await page.evaluate(async url=>{
     const req=new Request(url,{headers:{Range:"bytes=131073-133337"}});

     return new Promise((resolve,reject)=>{
       const xhr=new XMLHttpRequest();
       xhr.open("GET",req.url);
       xhr.responseType="arraybuffer";
       xhr.setRequestHeader("Range",req.headers.get("Range"));
       xhr.onload=()=>resolve([xhr.status,xhr.response.byteLength]);
       xhr.onerror=reject;
       xhr.send();
     });
   },fixture.media);
   assert.deepEqual(video,[206,2265]);
   await paired("detail");
   await page.setViewportSize({width:1440,height:900});
   await baseline.setViewportSize({width:1440,height:900});
   const comparison=async page=>{
   const back=page.getByRole("button",{name:/К исследованиям/});
   if(await back.isVisible()) await back.click();
   await page.locator(".tabs").getByText("Сегодня").click();
   await page.locator("#brief-comparison-link").click();
   if(await page.locator("#comparison-day").inputValue() !== fixture.day){
     await page.locator("#comparison-day").fill(fixture.day);
     await page.getByRole("button",{name:"Открыть день"}).click();
   }
   await page.waitForTimeout(500);
   await page.locator("#variant-a").waitFor();
   assert.equal(await page.locator(".pilot-card").count(),4);
   };
   await comparison(baseline);
   await comparison(page);
   await paired("comparison");
   await page.setViewportSize({width:1440,height:900});
   await page.locator(".tabs").getByText("Исследования").click();
   await page.getByText("Synthetic research",{exact:true}).first().click();
   await page.locator("#detail-title").waitFor();
   await page.getByRole("button",{name:"Отклонить",exact:true}).click();
   await page.locator("#main textarea").first().fill("Synthetic decision");
   await page.getByRole("button",{name:"Сохранить решение",exact:true}).click();
   await confirm();
   await page.waitForTimeout(450);
   if(await page.getByRole("button",{name:/К исследованиям/}).isVisible()) await page.getByRole("button",{name:/К исследованиям/}).click();
   await page.locator(".tabs").getByText("Сегодня").click();
   await page.locator("#brief-comparison-link").click();
   if(await page.locator("#comparison-day").inputValue() !== fixture.day){
     await page.locator("#comparison-day").fill(fixture.day);
     await page.getByRole("button",{name:"Открыть день"}).click();
   }
   await page.waitForTimeout(500);
   await page.locator("#variant-a").waitFor();
   assert.equal(await page.locator(".pilot-card").count(),4);
   await page.getByRole("radio",{name:"Пропустить оценку"}).check();
   await page.getByText("Сохранить оценку",{exact:true}).click();
   await page.locator("dialog.portal-confirm").waitFor();
   await page.evaluate(()=>window.dispatchEvent(new Event("pagehide")));
   await page.locator("#main").waitFor({state:"detached"});
   await page.evaluate(()=>window.dispatchEvent(new PageTransitionEvent("pageshow",{persisted:true})));
   await confirm();
   await page.getByText("Оценка сохранена",{exact:true}).waitFor();
   await page.waitForTimeout(350);
   await page.evaluate(()=>window.dispatchEvent(new Event("pagehide")));
   await page.getByLabel("PIN · 6 цифр").waitFor();
   assert.equal(await page.locator("#main").count(),0);
   await page.goto(fixture.origin+"/?access=devices");
   await page.getByLabel("PIN · 6 цифр").fill(fixture.pin);
   await page.getByText("Этот браузер",{exact:true}).waitFor();
   await page.getByRole("button",{name:"Выйти",exact:true}).click();
   await page.getByLabel("Логин").waitFor();
   assert.deepEqual(errors,[]);
   console.error("Original browser bundle and synthetic research decision verified");
 } finally {await browser.close()}
}
main().then(()=>process.exit(0),err=>{console.error(err.message);process.exit(1)})
