// Exercise the actual preview click handler with a deferred HTTP response.
const {readFileSync} = require('node:fs');
const {runInNewContext} = require('node:vm');
const assert = require('node:assert/strict');
const source = readFileSync(require('node:path').join(__dirname,'../windows-server/personal-video/app.js'),'utf8');
const elements = [];
function element(tag,text){
 const node = {tag,text,append(){},setAttribute(){},parentElement:{querySelector(){return null;}}};
 elements.push(node);return node;
}
let resolvePreview;
const api = () => new Promise(resolve => {resolvePreview=resolve;});
const scope={element, api, current:{busy:false}, playingId:null, refresh:async()=>{}};
runInNewContext(source.slice(source.indexOf('const ocrReviews='),source.indexOf('function reviewList'))+
 '\nglobalThis.configs=ocrReviews;',scope);
(async()=>{
 scope.ocrControls({id:'film',options:{roi:[0,.5,1,1]}});
 const test=elements.find(el=>el.text==='Thử OCR');
 const pending=test.onclick();
 const left=elements.filter(el=>el.tag==='input')[1];
 left.value='.1';left.oninput();
 resolvePreview({preview_id:'old', text:'走吧', timestamp_ms:200, jpeg:'fixture'});
 await pending;
 assert.equal(scope.configs.get('film').dirty,true);
 assert.equal(scope.configs.get('film').preview,undefined);
})().catch(error=>{console.error(error);process.exitCode=1;});
