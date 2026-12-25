/* N23：浏览器零密钥。进入页面的第一件事是清掉旧版本可能留下的钥匙：
   只清不读（不 getItem、不解析），之后整页不再写任何浏览器存储。
   旧版的 #key= 片段交接已作废：地址栏里若还带着片段，整段去掉，
   不解析内容（片段本来就不会发给服务器，但也不该留在历史里）。 */
(function dropLegacySecrets() {
  try {
    /* 旧版本只写过 localStorage/sessionStorage；cookie 与 IndexedDB 从未用过，
       这里也就不碰，免得「清理」本身变成一次存储写入。 */
    window.localStorage.removeItem("magnet-api-key");
    window.sessionStorage.removeItem("magnet-api-key");
  } catch (error) {
    /* 存储不可用：本来也没打算写 */
  }
  try {
    if (window.location.hash) {
      window.history.replaceState(
        null,
        "",
        window.location.pathname + window.location.search
      );
    }
  } catch (error) {
    /* 忽略 */
  }
})();
