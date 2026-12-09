// Fila de acções do cockpit OMNAI.
//
// 01-08-2026. O problema que isto resolve: até aqui, marcar "Feito" era um
// único fetch. Se esse fetch falhasse (rede a mudar de WiFi para 4G, ecrã a
// bloquear, o browser a matar o pedido ao mudar de aplicação), o cartão
// voltava ao ecrã e o único aviso era um toast que desaparecia em 4 segundos.
// No telemóvel isso lê-se como "marquei feito e voltou". A base de dados
// nunca reabriu nada: o item nunca chegou a ser fechado.
//
// Agora a decisão do David é gravada localmente ANTES de sair para a rede.
// O item fica enterrado no aparelho e nunca mais é desenhado, mesmo que o
// servidor demore ou o telefone esteja offline. A fila reenvia sozinha até
// o servidor confirmar, e sobrevive a fechar a app.

(function (global) {
  "use strict";

  var K_MORTOS = "omnai_mortos_v1";
  var K_FILA = "omnai_fila_v1";
  var DIAS_MEMORIA = 7;
  var TENTATIVAS_MAX = 40;

  function ler(chave, fallback) {
    try { return JSON.parse(localStorage.getItem(chave)) || fallback; }
    catch (e) { return fallback; }
  }

  function gravar(chave, valor) {
    try { localStorage.setItem(chave, JSON.stringify(valor)); }
    catch (e) { /* modo privado: perde-se a persistência, não a sessão */ }
  }

  // Ids que o David fechou. Guardados 7 dias, tempo de sobra para o servidor
  // confirmar e para o item deixar de vir nas listas.
  function mortos() {
    var m = ler(K_MORTOS, {});
    var limite = Date.now() - DIAS_MEMORIA * 86400000;
    var mudou = false;
    for (var k in m) { if (m[k] < limite) { delete m[k]; mudou = true; } }
    if (mudou) gravar(K_MORTOS, m);
    return m;
  }

  function enterrado(id) { return !!mortos()[id]; }

  function enterrar(id) {
    var m = mortos();
    m[id] = Date.now();
    gravar(K_MORTOS, m);
  }

  function desenterrar(id) {
    var m = mortos();
    delete m[id];
    gravar(K_MORTOS, m);
  }

  function enfileirar(id, accao, dias) {
    var f = ler(K_FILA, []);
    f = f.filter(function (a) { return a.id !== id; });
    f.push({ id: id, accao: accao, dias: dias || 7, tentativas: 0, ts: Date.now() });
    gravar(K_FILA, f);
    estado();
  }

  function estado() {
    var f = ler(K_FILA, []);
    var el = document.getElementById("fila");
    if (!el) return;
    if (!f.length) { el.style.display = "none"; return; }
    el.style.display = "block";
    el.textContent = f.length === 1
      ? "1 acção por sincronizar"
      : f.length + " acções por sincronizar";
  }

  function avisar(txt) {
    if (typeof global.mostrarErro === "function") global.mostrarErro(txt);
  }

  var aEnviar = false;

  async function enviarFila() {
    if (aEnviar) return;
    aEnviar = true;
    try {
      var f = ler(K_FILA, []);
      while (f.length) {
        var a = f[0];
        var ok = false;
        try {
          var r = await fetch(
            "/api/inbox/action?id=" + encodeURIComponent(a.id) +
            "&action=" + encodeURIComponent(a.accao) + "&days=" + (a.dias || 7),
            { method: "POST", keepalive: true });
          if (!r.ok) throw new Error("HTTP " + r.status);
          var j = await r.json().catch(function () { return {}; });
          // aplicado=false significa que o servidor já o tinha fechado.
          // Não é erro: o objectivo estava cumprido.
          ok = true;
        } catch (e) {
          a.tentativas = (a.tentativas || 0) + 1;
          gravar(K_FILA, f);
          if (a.tentativas < TENTATIVAS_MAX) { estado(); return; }
          f.shift();
          gravar(K_FILA, f);
          desenterrar(a.id);
          avisar("Não consegui gravar uma acção depois de " + TENTATIVAS_MAX +
                 " tentativas. Esse item vai voltar à lista.");
          continue;
        }
        if (ok) { f.shift(); gravar(K_FILA, f); }
      }
    } finally {
      aEnviar = false;
      estado();
    }
  }

  global.enterrado = enterrado;
  global.enterrar = enterrar;
  global.enfileirar = enfileirar;
  global.enviarFila = enviarFila;
  global.estadoFila = estado;

  global.addEventListener("online", enviarFila);
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) enviarFila();
  });
  document.addEventListener("DOMContentLoaded", function () {
    estado();
    enviarFila();
  });
})(window);
