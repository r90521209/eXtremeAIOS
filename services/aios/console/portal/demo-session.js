// XAIOS-317：示範通行碼的交付（操控台與產品畫面共用；XAIOS-344、XAIOS-347 照用）。
// 視窗網址為 #demo=<通行碼>：載入時讀出，立即從網址列移除，只存在本分頁的 sessionStorage，之後只放在 X-Demo-Token 標頭。
(function(){
const KEY='aiosDemoToken';
const found=/^#demo=(.*)$/.exec(location.hash);
if(found){
 history.replaceState(null,'',location.pathname+location.search);
 if(found[1])sessionStorage.setItem(KEY,found[1]);
}
window.demoSession={token:()=>sessionStorage.getItem(KEY)};
})();
