#pragma once
static const char WIFI_SETUP_UI[] PROGMEM = R"HTML(<!doctype html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect to Wi-Fi</title>
<style>
*{box-sizing:border-box}body{font:16px system-ui,sans-serif;background:#f2f0e9;color:#222b27;margin:0;padding:20px}main{max-width:440px;margin:6vh auto;background:white;border:1px solid #dddcd5;border-radius:12px;padding:20px}h1{font-size:24px;margin:0 0 8px}p{line-height:1.45}label{display:block;margin:14px 0 5px}input,select,button{font:inherit;width:100%;padding:10px;border:1px solid #aaa;border-radius:7px}button{margin-top:12px;border:0;background:#265745;color:white;cursor:pointer}button:disabled{opacity:.55}#message{min-height:24px}small{color:#5b675e}
</style>
<main><h1>Connect to Wi-Fi</h1><p>Choose your network and enter its password. The ESP32 saves these settings in nonvolatile storage.</p>
<button id="scan" type="button">Scan for networks</button><label for="networks">Nearby networks</label><select id="networks"><option value="">Choose a network</option></select>
<label for="ssid">Network name</label><input id="ssid" maxlength="32" autocomplete="off" required>
<label for="password">Password</label><input id="password" type="password" maxlength="63" autocomplete="new-password">
<button id="connect" type="button">Save and connect</button><p id="message" role="status" aria-live="polite"></p><small>The password is stored on this device and is never shown on the screen or returned by its API.</small></main>
<script>
const $=id=>document.getElementById(id),scan=$('scan'),connect=$('connect'),message=$('message');
async function networks(){scan.disabled=true;message.textContent='Scanning…';try{const r=await fetch('/setup/networks',{cache:'no-store'}),d=await r.json();if(!r.ok)throw Error(d.error||'Scan failed');const list=$('networks');list.replaceChildren(new Option('Choose a network',''));for(const n of d.networks){const o=new Option(n.ssid+' · '+n.rssi+' dBm · '+(n.secure?'secured':'open'),n.ssid);list.add(o)}message.textContent=d.networks.length?'Choose a network, or type a hidden network name.':'No networks found. You can type a hidden network name.'}catch(e){message.textContent=e.message}finally{scan.disabled=false}}
$('networks').onchange=()=>{if($('networks').value)$('ssid').value=$('networks').value};scan.onclick=networks;
connect.onclick=async()=>{const ssid=$('ssid').value,password=$('password').value;if(!ssid){message.textContent='Enter or choose a network name.';return}connect.disabled=true;scan.disabled=true;message.textContent='Saving settings and trying to connect…';try{const r=await fetch('/setup/connect',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({ssid,password})}),d=await r.json();if(!r.ok)throw Error(d.error||'Could not connect. Check the network name and password, then try again.');message.textContent='Connected. The ESP32 is restarting and will join this network.';$('password').value=''}catch(e){message.textContent=e.message}finally{connect.disabled=false;scan.disabled=false}};
networks();
</script></html>)HTML";
