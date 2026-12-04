# LEGIT VIEWS — mini-app Telegram (Pocket Option, lecture seule)

Graphique d'analyse avec bougies, 13 indicateurs, outils de dessin, alertes et **tous les actifs de Pocket Option** (devises réelles et OTC, crypto, matières, actions, indices), à ouvrir depuis ton bot Telegram.

```
Mini-app (web/)  ──wss──▶  Relais (relay/)  ──SSID──▶  Pocket Option
 GitHub Pages               ton serveur / PC             (même bibliothèque que ton bot)
```

- **web/** : la page. Elle va sur GitHub Pages (HTTPS, obligatoire pour Telegram). Elle ne contient aucun secret.
- **relay/** : petit programme Python qui garde ton SSID, lit les actifs, bougies et prix, et les envoie à la page. Il ne passe **aucun ordre**.
- **telegram_snippet.py** : le bouton à ajouter dans ton bot (rien n'est modifié dans AdminLegiT).

## 0. Sécurité avant tout

1. Le dossier AdminLegiT contient un `.env` avec le jeton du bot et n'a pas de `.gitignore`. Ne le mets jamais sur GitHub. Comme ce fichier a été partagé, régénère le jeton dans BotFather (`/revoke`) par précaution.
2. Ton SSID donne accès à ton compte Pocket Option. Il ne va que dans les variables d'environnement du relais. S'il a été montré quelque part, déconnecte-toi puis reconnecte-toi sur Pocket Option pour en obtenir un nouveau.
3. Le dépôt GitHub de ce dossier ne doit contenir ni `.env`, ni SSID, ni jeton (le `.gitignore` fourni les exclut).

## 1. Publier la page sur GitHub

```bash
cd legit-views
git init -b main
git add .
git commit -m "LEGIT VIEWS mini-app"
git remote add origin https://github.com/TON-COMPTE/TON-DEPOT.git   # crée d'abord le dépôt vide (public) sur github.com
git push -u origin main
```

Sur GitHub : **Settings → Pages → Build and deployment → Source : GitHub Actions**. Après 1 à 2 minutes, la page est en ligne sur `https://TON-COMPTE.github.io/TON-DEPOT/`.
(Le dépôt peut être public : il ne contient aucun secret. Pages sur dépôt privé demande un abonnement payant.)

## 2. Lancer le relais

Variables à renseigner (voir `relay/.env.example`) :

| Variable | Valeur |
|---|---|
| `PO_SSID` | le message complet `42["auth",{...}]`, comme dans le `.env` du bot |
| `BOT_TOKEN` | le jeton du bot |
| `ALLOWED_USER_IDS` | ton id Telegram (ou `ADMIN_IDS`). Option : `VIP_CHAT_ID` pour autoriser les membres d'un groupe |
| `ALLOWED_ORIGINS` | `https://TON-COMPTE.github.io` |
| `ACCESS_KEY` | (pour Chrome / Safari) une clé perso aléatoire de 16 caractères minimum, ex. générée avec `python -c "import secrets;print(secrets.token_urlsafe(24))"` |

**Option A : sur ton PC / Termux, avec un tunnel gratuit Cloudflare**
```bash
cd relay
pip install -r requirements.txt
cp .env.example .env     # remplis-le
python relay.py          # écoute sur le port 8787
cloudflared tunnel --url http://localhost:8787
```
`cloudflared` affiche une adresse `https://xxxx.trycloudflare.com` : ton relais est `wss://xxxx.trycloudflare.com/ws`. Cette adresse change à chaque relance ; pour une adresse fixe, crée un « named tunnel » Cloudflare.

**Option B : serveur permanent** (VPS, Render, Railway, Fly.io…) avec le `Dockerfile` de `relay/`. Renseigne les variables dans l'interface de l'hébergeur (jamais dans GitHub) et utilise l'adresse `wss://…/ws` fournie.

Vérifier : ouvre `https://ADRESSE/health` → `{"ok": true, "source": "demo", "assets": …}`.

> Si le bot et le relais utilisent le **même SSID en même temps** et que l'un des deux se déconnecte, c'est probablement la cause : décale-les ou donne un SSID différent au relais.

## 3. Relier la page au relais

Édite `web/config.js` (directement sur GitHub, bouton crayon) :
```js
window.APP_CONFIG = { RELAY_URL: "wss://xxxx.trycloudflare.com/ws" };
```
Valide (commit) : la page se republie toute seule.

## 4. Ouvrir depuis Telegram

- Le plus rapide : **@BotFather → `/setmenubutton`** → ton bot → l'adresse de la page → un nom (ex. « Graphique »).
- Ou dans le code du bot : copie `telegram_snippet.py` (commande `/chart` + bouton de menu), avec `WEBAPP_URL` dans ton `.env`.

## 5. Ouvrir sur PC (Chrome / Safari)

Aucun champ à remplir dans la page : le **SSID n'est que dans le `.env` du relais** (admin), et il sert à tous les utilisateurs autorisés.
Ouvre une seule fois `https://TON-COMPTE.github.io/TON-DEPOT/#k=TA_CLE_ACCES` (la valeur de `ACCESS_KEY`). La page retient la clé dans ce navigateur puis l'efface de l'adresse. Ensuite, ouvre simplement l'adresse sans rien ajouter.
Dans Telegram, rien à saisir : ton compte Telegram t'identifie (`ALLOWED_USER_IDS`).
L'adresse du relais (`wss://…/ws`) se règle une fois pour tous : variable GitHub `RELAY_URL` (Settings → Secrets and variables → Actions → Variables) ou ligne dans `web/config.js`. Pour un essai local : `index.html?relay=ws://localhost:8787/ws`.

## Arachne, l'araignée-robot

Tu fais tes analyses toi-même (dessins, indicateurs, délais). Pour être aidé, **appuie sur le bouton rond en bas à droite du graphique** : l'araignée entre, et le renvoyer se fait dans son panneau.
- **Elle agit comme toi** : elle appuie vraiment sur « ··· », ouvre Dessins, choisit Rectangle ou Tendance, trace, change la période (S5 quand le prix touche une zone, puis retour), puis remet ta période.
- **Elle trace selon ta stratégie** *Liquidity Reversal* (fichier JSON) : zones de liquidité M1, tendance, confirmation S5 par bougie englobante.
- **Elle montre pourquoi, sans parler** : point rose sur la bougie d'origine, trait pointillé jusqu'à la fin de l'impulsion (+x ATR), raison écrite dans la zone.
- **Elle efface visuellement** une zone devenue fausse : elle va dessus, la sélectionne, appuie sur la corbeille.
- **Si une zone est mal tracée** : panneau Arachne → « Corriger les zones » (elle efface et retrace) ou « Tout effacer ».
- **Elle se balade** sur tout le graphique tant qu'il n'y a pas de confirmation, sort de l'écran quelques secondes, revient.
- **Elle ne parle qu'à l'alerte** (flèche CALL/PUT, anneau 60 s, son, une bulle), dans la page. **Aucun message Telegram** pour ces signaux.
- Ses tracés restent sur le graphique quand tu la renvoies.

## Utilisation

- **Actif** : bouton en haut à gauche (deux drapeaux + nom). Recherche, Réels/OTC, catégories, favoris ★, taux de gain.
- **Menu « ··· »** : Délais (S5 à D1), Types de graphiques, Indicateurs (30, avec étoiles et réglages), Dessins (12 outils dont Éventail de Fibonacci, Canal parallèle, Fourchette d'Andrews), Alerte de prix, Arachne, Aimant, Recentrer, Capture, Thème.
- **Économie de connexion** : seuls l'actif affiché, tes favoris et les lignes visibles de la liste reçoivent des prix en direct.
- **Alertes** : le relais surveille le prix même quand la page est fermée et t'écrit sur Telegram.

## Dépannage

| Symptôme | Cause probable |
|---|---|
| « Accès refusé » | dans Telegram : ton id n'est pas dans `ALLOWED_USER_IDS`. Dans Chrome/Safari : clé d'accès absente ou fausse (rouvre la page avec `#k=TA_CLE`) |
| « Origine refusée » | `ALLOWED_ORIGINS` ne correspond pas exactement à `https://TON-COMPTE.github.io` |
| « Reconnexion… » en boucle | adresse du relais fausse, relais arrêté ou tunnel relancé (nouvelle adresse) |
| Liste vide | SSID expiré ou invalide : regarde les logs du relais, renouvelle le SSID |
| Pas de prix en direct, bougies présentes | la version de BinaryOptionsToolsV2 n'a pas d'abonnement natif : le relais lit alors la bougie de 5 s chaque seconde (un peu plus lent). Vois les logs |

## Limites à connaître

- L'accès à Pocket Option passe par une bibliothèque non officielle (comme ton bot) : leur format peut changer.
- Le relais a été testé de bout en bout avec un marché simulé (`SOURCE=sim`), pas avec un vrai compte : fais un premier essai en compte démo et regarde les logs.
- Test sans compte : `SOURCE=sim DEV_NO_AUTH=1 python relay.py` puis `RELAY_URL: "ws://localhost:8787/ws"` (jamais `DEV_NO_AUTH` en production).
