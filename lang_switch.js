
(function () {
  'use strict';

  var config = window.SITE_LANGUAGES;
  if (!config || !config.available || config.available.length < 2) return;

  var DEFAULT = config.default || 'en';
  var BASE = (config.base || '').replace(/\/+$/, '');
  var STORAGE_KEY = 'site.lang';
  var codes = config.available.map(function (language) { return language.code; });

  function sitePath() {
    var path = window.location.pathname;
    if (BASE && path.indexOf(BASE) === 0) path = path.slice(BASE.length);
    return path || '/';
  }

  function currentCode() {
    var prefix = sitePath().split('/')[1];
    return prefix && prefix !== DEFAULT && codes.indexOf(prefix) !== -1 ? prefix : DEFAULT;
  }

  function carriedQuery() {
    var params = new URLSearchParams(window.location.search);
    params.delete('lang');
    var rest = params.toString();
    return rest ? '?' + rest : '';
  }

  function urlFor(code) {
    var path = sitePath();
    var current = currentCode();
    if (current !== DEFAULT) path = path.slice(current.length + 1) || '/';
    var target = code === DEFAULT ? path : '/' + code + path;
    return BASE + target + carriedQuery() + window.location.hash;
  }

  function storedChoice() {
    try { return window.localStorage.getItem(STORAGE_KEY); } catch (error) { return null; }
  }

  function remember(code) {
    try { window.localStorage.setItem(STORAGE_KEY, code); } catch (error) {  }
  }

  function detectedCode() {
    var wanted = window.navigator.languages || [window.navigator.language || ''];
    for (var index = 0; index < wanted.length; index++) {
      var tag = String(wanted[index]).toLowerCase();
      if (codes.indexOf(tag) !== -1) return tag;
      var base = tag.split('-')[0];
      if (codes.indexOf(base) !== -1) return base;
    }
    return null;
  }

  function route() {
    var override = new URLSearchParams(window.location.search).get('lang');
    if (override && codes.indexOf(override) !== -1) {
      remember(override);
      if (override !== currentCode()) {
        window.location.replace(urlFor(override));
        return true;
      }
      return false;
    }

    if (currentCode() !== DEFAULT) {
      if (!storedChoice()) remember(currentCode());
      return false;
    }

    var choice = storedChoice();
    if (!choice) {
      choice = detectedCode() || DEFAULT;
      remember(choice); // decided once: a later visit is never re-detected
    }
    if (choice !== DEFAULT && codes.indexOf(choice) !== -1) {
      window.location.replace(urlFor(choice));
      return true;
    }
    return false;
  }

  function renderSwitcher() {
    var host = document.querySelector('[data-lang-switcher]');
    if (!host) return;
    var current = currentCode();
    config.available.forEach(function (language) {
      var link = document.createElement('a');
      link.href = urlFor(language.code);
      link.textContent = language.name; // each language written in its own name
      link.setAttribute('lang', language.code);
      link.setAttribute('hreflang', language.code);
      if (language.code === current) link.setAttribute('aria-current', 'true');
      link.addEventListener('click', function () { remember(language.code); });
      host.appendChild(link);
    });
  }

  if (route()) return;

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', renderSwitcher);
  } else {
    renderSwitcher();
  }
})();
