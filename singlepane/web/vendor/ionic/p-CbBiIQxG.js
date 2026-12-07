/*!
 * (C) Ionic http://ionicframework.com - MIT License
 */
import{h as o}from"./p-BChJkQUV.js";import{q as r,u as a}from"./p-DXP3e75r.js";const s=({overlay:s,edge:e})=>o("div",{class:"ion-overlay-focus-boundary",tabIndex:0,"aria-hidden":"true",onFocus:o=>((o,s,e)=>{const n=o.shadowRoot?o:o.querySelector(".ion-overlay-wrapper");if(!n)return;const t=s.relatedTarget,i=null!==t&&t!==o&&(o.contains(t)||!0===o.shadowRoot?.contains(t));("start"===e?!i:i)?r(n,o):a(n,o)})(s,o,e)});export{s as O}