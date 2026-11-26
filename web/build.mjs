import {readFile,writeFile,mkdir,readdir,unlink} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {fileURLToPath} from 'node:url';
import path from 'node:path';
const root=path.dirname(fileURLToPath(import.meta.url));
const out=path.resolve(root,'../app/quark_vod/static');
await mkdir(out,{recursive:true});
const assets=[];const check=process.argv.includes('--check');async function output(name,content){if(check){if(await readFile(path.join(out,name),'utf8')!==content)throw Error('Stale frontend artifact: '+name);}else await writeFile(path.join(out,name),content);}
async function emit(source,extension){const name='admin-'+createHash('sha256').update(source).digest('hex').slice(0,12)+'.'+extension;await output(name,source);assets.push(name);return name;}
const model=await emit(await readFile(path.join(root,'src/model.js'),'utf8'),'js');
const configuration=await emit((await readFile(path.join(root,'src/configuration.js'),'utf8')).replaceAll('__MODEL__','./'+model),'js');
const workbench=await emit((await readFile(path.join(root,'src/workbench.js'),'utf8')).replaceAll('__MODEL__','./'+model).replaceAll('__CONFIGURATION__','./'+configuration),'js');
const legacy=await emit((await readFile(path.join(root,'src/legacy.js'),'utf8')).replaceAll('__MODEL__','./'+model).replaceAll('__WORKBENCH__','./'+workbench),'js');
const css=await emit(await readFile(path.join(root,'src/admin.css'),'utf8'),'css');
// Relative URLs preserve a reverse proxy prefix and never depend on the host root.
const html=(await readFile(path.join(root,'src/index.html'),'utf8')).replace('__CSS__','admin-assets/'+css).replace('__JS__','admin-assets/'+legacy);
await output('admin.html',html);
await output('admin-manifest.json',JSON.stringify({version:1,entry:'admin.html',assets:assets.sort()},null,2)+'\n');
for(const name of await readdir(out))if(/^admin-[0-9a-f]{12}\.(css|js)$/.test(name)&&!assets.includes(name)){if(check)throw Error('Obsolete frontend artifact: '+name);await unlink(path.join(out,name));}
console.log('Built admin.html and '+assets.length+' content-addressed assets.');
