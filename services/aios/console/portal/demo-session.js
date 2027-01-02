// ===== 啟動通行碼（XAIOS-344；產品畫面與操控台共用，XAIOS-317 沿用）=====
// 視窗網址為 /#demo=<通行碼>：載入時讀出，立即用 history.replaceState 從網址列移除，存在本分頁的 sessionStorage，
// 只經 X-Demo-Token 標頭送出（# 之後的部分不會送到伺服器）。不寫入日誌，也不顯示在畫面上。
(function(){
const KEY='demoToken';
const found=/^#demo=(.+)$/.exec(location.hash);
if(found){sessionStorage.setItem(KEY,found[1]);history.replaceState(null,'',location.pathname+location.search)}
window.DemoSession={
 present:()=>!!sessionStorage.getItem(KEY),
 headers:()=>({'X-Demo-Token':sessionStorage.getItem(KEY)||''}),
 clear:()=>sessionStorage.removeItem(KEY),
 // XAIOS-347：產品畫面被關掉時，從操控台另開一個視窗；新視窗讀到 # 後立即移除（見上）。
 openProduct:()=>{const t=sessionStorage.getItem(KEY);if(t)window.open('/#demo='+t,'_blank','popup,noopener,width=1280,height=800')}};
})();
