# Revue manuelle des 100 artistes ayant le plus de titres

Date : 2026-11-14, après l'application des règles `farm_fort`, `isrc_block` et `episode`.
Données : prod, lecture seule. Chaque artiste a été relu à la main à partir de son profil (provenance des titres, éditeurs ISRC, albums, sets liés, échantillons de titres).

## 1. Ce qu'il faut retenir

- **Sur les 100 artistes, 30 seulement sont de vrais artistes dont le volume s'explique** (Miles Davis, Armin van Buuren, Dolly Parton, Tiësto, Louie Vega…). Pour eux, 400 à 2 000 titres sur Deezer est normal : remixes, versions longues, lives, rééditions et compilations.
- **58 sont des homonymes regroupés** : une seule fiche Deezer qui mélange des dizaines d'artistes portant le même nom (« balance », « Truth », « Frost », « Nora », « Peter »…). Ils ont typiquement 100 à 250 éditeurs ISRC différents, alors qu'un vrai artiste en a 5 à 50.
- **Les 12 autres** se répartissent ainsi :
  - 3 fermes de musique fonctionnelle (Chill Out, House Music, Azure) ;
  - 3 comptes funk BR (MC GW, Mc Magrinho, Mc MN) ;
  - 1 label présenté comme artiste (Authentic Records) ;
  - 1 émission radio (Get Physical Radio) ;
  - 4 vrais artistes contaminés par un homonyme ou des rééditions (Miles Davis, Armin, David Morales, Paul Johnson).
- **Environ 42 600 des 63 758 titres visibles de ces 100 artistes sont suspects** :
  - ~34 500 titres d'homonymes ;
  - ~2 900 titres de fermes ;
  - ~1 700 titres de funk BR ;
  - ~840 titres du label ;
  - le reste chez des vrais artistes, majoritairement légitime (voir §5).
- **La cause principale n'est pas le backfill lui-même, mais ce qui l'alimente : de faux liens « artiste ↔ set ».** Le lien set reconnaît comme DJ un nom d'émission, de soirée, de lieu, de mois ou une expression de genre. L'artiste passe alors en tier 1 de la cohorte, et le backfill importe toute sa fiche Deezer. Ensuite, la veille de sorties continue d'importer chaque jour les nouveautés de tous ses homonymes.
- **Le problème dépasse le top 100.** Dans la cohorte tier 1, 992 artistes n'ont pour seul signal que des sets, avec au plus 5 titres au catalogue. 485 d'entre eux ont été backfillés, pour **~55 000 titres** visibles.

## 2. Méthode

1. Sélection des 100 artistes non masqués qui ont le plus de titres visibles (`scope='shared'`, `hidden_reason IS NULL`).
2. Extraction de leurs 63 758 titres visibles avec, pour chacun :
   - la provenance : backfill de discographie (`enrich_priority = 10`), veille de sorties (`artist_activity`), set, bibliothèque ;
   - l'ISRC, le label, les albums, les co-artistes, les genres, la date, la durée.
3. Profil par artiste :
   - nombre d'éditeurs ISRC (5 premiers caractères) et part des 3 principaux ;
   - **part ancrée**, c'est-à-dire la part des titres hors set et hors bibliothèque dont l'éditeur apparaît aussi sur un titre réellement joué par l'artiste (set ou bibliothèque) ;
   - albums principaux, titres répétés, mots-clés (slowed, live, remix, karaoké, relax…), échantillons aléatoires, titres des sets liés, signaux de la cohorte.
4. Lecture et classement à la main, artiste par artiste. Les notes brutes, le script et les CSV sont listés en annexe.

**Comment lire la colonne « titres suspects »** : c'est le nombre de titres hors set et hors bibliothèque dont l'éditeur n'est pas ancré.
- Pour un homonyme ou une ferme, c'est une bonne estimation du nombre de titres à masquer.
- Pour un vrai artiste, ces titres sont en général légitimes : sorties sur d'autres labels, rééditions. Ce n'est qu'un indicateur, à relire.

## 3. Répartition

| Catégorie | Artistes | Titres visibles | Titres suspects | Principale porte d'entrée |
|---|---|---|---|---|
| Vrai artiste, volume normal | 30 | 16 082 | (2 575, surtout légitimes) | sets (20), bibliothèque (10) |
| Vrai artiste contaminé | 4 | 4 234 | ~924 dont une partie légitime | sets, bibliothèque |
| **Homonyme regroupé** | **58** | **36 795** | **~34 548** | **faux liens set (56)**, bibliothèque (2) |
| Ferme fonctionnelle | 3 | 2 909 | ~2 899 | faux lien set (2), veille (1) |
| Funk BR | 3 | 2 332 | ~1 688 (veille) | veille |
| Label présenté comme artiste | 1 | 841 | 841 | veille |
| Émission radio | 1 | 565 | ~545 versions « Mixed » | sets |
| **Total** | **100** | **63 758** | **~42 600** | |

Les homonymes ne sont pas des titres « poubelle ». Ce sont de vrais morceaux d'autres artistes qui portent le même nom : du métal norvégien, des comptines indiennes, des prières malaisiennes, des livres audio allemands, du karaoké italien… Ils n'ont rien à faire dans le catalog d'un DJ, et n'y sont entrés que par un faux lien.

## 4. Les causes

### 4.1 Faux liens artiste ↔ set : la cause principale

Le lien automatique (C13.c) prend souvent le **nom d'une émission, d'une soirée ou d'un lieu** pour le nom du DJ. Types relevés dans le top 100 (titres de sets réels) :

| Type de faux lien | Exemples de titres de set | Artistes concernés |
|---|---|---|
| Émission « X w/ Y » ou « X with Y » | « Paradox w/ Ryan Ross », « Vertigo w/ Bajatière @ Kiosk Radio », « Crescendo w/ Stu Lewis », « Hypnotic Funk w/ MANI », « Sound Of The Underground w/ Alberto » | Paradox, Vertigo, Crescendo, mani, ALBERTØ, Daydream, Pure, West… |
| Podcast ou série numérotée | « ANTIDOTE PODCAST 120 », « Arya Podcast 011 », « SYNERGY 063: DJ FEMMÉ », « RC:030 Faro », « chameleon #93 », « ⚫️ Nocturne (Épisode 485) », « Glitch Podcast 127 » | Antidote, Arya, Synergy, RC, Chameleon, Nocturne, Glitch, Komorebi |
| Soirée ou club « X - date » | « TRUTH - 12 October 2026 », « MAMBA - 22 August 2026 », « Balance with Onset », « Paradise with Antss », « Utopia Presents », « CoOp Presents » | Truth, Mamba, balance, Paradise, Utopia, Coop, Versa, Endless |
| Animateur radio (prénom) | « Minor Mornings - Peter », « The Breakfast Show - moe. & … », « open shades - michi », « Rich & Johnny's Inzane Michigan » | Peter, Moe, MIchi, Rich, Sami, Cyrus, Ari |
| Expression de genre | « Deep House **Chill Out** Lounge Music », « Best Deep **House Music** Mix », « [Ambient, **Glitch**, …] », « **Rhythm** & Grime », « **Sunset** Session » | Chill Out (146 sets), House Music (109), Glitch, Rhythm, Sunset |
| Lieu | « Boiler Room: **Tokyo** », « Womb, **Tokyo** », « Circo Loco, **The End**, Londra », « at **the End** of the Universe » | Tokyo (23 sets), The End |
| **Mois** | « LOOSE LIPS TAKEOVER - 08/**May**/2020 », « Techno Zone #10 [**May**.2026] », « Sundays are for... [**May**/26] » | May |
| Format ou qualité vidéo | « Mark Farina - Seasons One (1996) [**HD**] », « Monolink (**Hybrid**) @ Fusion », « hybrid live » | HD (32 sets), Hybrid |
| Locution ou découpe | « Dancehall Mix ft … & **More** », « Ari **&/or** Dion », « Equinox & Dev/**Null** », « **T** - LABEL », « (**M**)Wilde Hilde » | More, Ari, Null, T, -M- |

Trois sets en 12 mois suffisent pour passer en tier 1. Un nom d'émission hebdomadaire franchit donc ce seuil très vite : Moe a 26 sets, Antidote 51, Utopia 32.

### 4.2 Bibliothèque reliée à la mauvaise fiche Deezer

Trois homonymes sont entrés par la bibliothèque, sans aucun set : **Elle**, **Hud** et en partie **HD**. Un titre de la bibliothèque est rattaché à une fiche Deezer homonyme, et le backfill (critère `a_lib`) importe ensuite toute cette fiche. Pour Hud, ce sont 382 titres de prières malaisiennes, de musique galloise et de rap, avec 0 % ancrés.

### 4.3 Le backfill importe la fiche Deezer entière

Le backfill de discographie (C14.a phase 2) importe tout ce que Deezer range sous l'id de l'artiste, sans vérifier que c'est cohérent. Sur les 58 homonymes, 34 449 des 36 795 titres visibles viennent du backfill. Il n'existe aucun garde-fou sur la diversité des éditeurs, alors que c'est le signal le plus net d'une fiche homonyme.

### 4.4 La veille continue d'alimenter le problème

Une fois l'homonyme en tier 1, `check_followed_artists` vérifie ses sorties **chaque jour** et importe les nouveautés de tous les homonymes. Exemples dans le stock : Nora 200 titres, Vertigo 135, Paradox 121. Sur les 30 derniers jours, la veille a créé 782 titres via les 58 homonymes et 787 via les comptes funk, fermes et label du top 100.

Les fermes passent aussi par la veille. **Azure** (tier 2, entré par un seul set, « Chikyu-u Podcast #4 Azure ») a 544 titres datés de 2026, tous importés par la veille : des albums « instrument jazz 2/8/9/15/18 » et « Dembow Diamante/Plata ».

### 4.5 Les limites de l'ancrage

- **Un label se protège lui-même.** Authentic Records n'a qu'un éditeur, et Get Physical Radio a le label `DEBE7`. Un ou deux titres en set suffisent à « ancrer » tout le reste.
- **Un seul titre en set peut ancrer un vrai artiste hors sujet.** HD a été relié à des sets par la mention « [HD] ». Le backfill a ramené HD, rappeur de la Bay Area (562 titres de l'éditeur `USBAE`), et ces titres sont ancrés à 64 % grâce à un seul titre de set.
- **Un vrai artiste réédité peut être peu ancré.** Mouloudji n'a que 17 % de titres ancrés, -M- 35 %, André Popp 48 % : leurs rééditions sortent chez d'autres éditeurs. L'ancrage seul ne suffit donc pas, il faut aussi la garde sur le nombre d'éditeurs.

### 4.6 La règle de la veille : « un artiste lié à un set n'est jamais masqué »

Cette règle protège précisément ces homonymes, puisque leurs liens sets sont faux. Les 56 homonymes entrés par les sets restent tous visibles en tant qu'artistes.

## 5. Fiches par artiste

**Légende des catégories :**
- **R** : vrai artiste, volume normal ;
- **R+** : vrai artiste avec du bruit ;
- **H** : homonyme regroupé ;
- **F** : ferme ;
- **FK** : funk BR ;
- **L** : label ;
- **S** : émission.

**Légende des autres colonnes :**
- **Entrée** : comment l'artiste est entré dans la cohorte ;
- **Sets** : nombre de sets racines liés ;
- **Suspects** : titres non ancrés (voir §2).

| # | Artiste | Visibles | Cat. | Entrée | Sets | Suspects | Pourquoi autant de titres / titres suspects |
|---|---|---|---|---|---|---|---|
| 1 | Miles Davis | 2 093 | R+ | set | 9 | 597 | Discographie réelle + rééditions du domaine public (« Take Five Original Albums » ×125, « INTEGRAL MILES DAVIS », éditeurs `FR67W`/`UKU6H`/`GBCJQ`, titres « (From the Album: …) »). « The Theme » ×39, « So What » ×22. Doublons de rééditions, pas de faux. |
| 2 | MC GW | 1 411 | FK | veille | 0 | 894 | 1 314 titres via la veille, 2026, 161 éditeurs, 213 « (SLOWED) ». Crédité en featuring sur les titres d'autres DJ funk (1 161 titres où la chaîne plate est un autre nom). |
| 3 | balance | 1 379 | H | set | 12 | 1 360 | Soirée « Balance with Onset ». Backfill de 153 éditeurs, dont une ferme IA (`QZMWW` ×492, `QZMEV` : « Ashes Dos Behind a Czar », « Galaxy After the Wife »). |
| 4 | Chill Out | 1 301 | F | set | 146 | 1 300 | Expression de genre dans 146 titres de sets. 1 549 titres déjà masqués, il en reste 1 300 (relax/sleep, « Lofi Vibes », « Soothing Sleep Music »). |
| 5 | Truth | 1 255 | H | set | 8 | 964 | Soirée « TRUTH - date ». Le vrai Truth (dubstep néo-zélandais) est ancré (232 titres), le reste est un mélange de rap, R&B, etc. sur 171 éditeurs. |
| 6 | Frost | 1 203 | H | set | 6 | 1 143 | « Frost Sessions - Alex Frost ». 243 éditeurs, 4 % ancrés : rap, black metal suédois, brésilien. |
| 7 | Paradox | 1 131 | H | set | 13 | 1 086 | Émission « Paradox w/ Ryan Ross ». Ferme IA `QT62V`/`QT4K4`/`QT62U` (albums de 25 titres génériques), musique thaï, indienne. |
| 8 | Daniel | 1 122 | H | set | 14 | 1 055 | « Bruno & Daniel ». Karaoké italien, après-ski autrichien, éthiopien, sax. |
| 9 | Vertigo | 1 116 | H | set | 8 | 1 116 | Émission « Vertigo w/ … @ Kiosk Radio ». 0 % ancrés, aucun titre au catalog avant le backfill. 135 titres via la veille. |
| 10 | Armin van Buuren | 1 075 | R+ | set | 24 | 8 | Armada, 99 % ancrés. Bruit = versions (« Mixed » ×358, remixes, extended). Reste ASOT : **ASOT 950 Part 1/2 (32 titres, raté par la règle `episode`)**, jingles « A State Of Trance (ASOT 950 - Part 1) (Requested by …) » ×27. Compilations ASOT gardées (décision). |
| 11 | House Music | 1 061 | F | set | 109 | 1 055 | Expression de genre dans 109 sets. Ferme : co-crédits « psytrance », « Techno Masters », « Deep » ; « Breath of Hope (Slowed & Reverb / Sped Up) ». 385 déjà masqués. |
| 12 | Dolly Parton | 984 | R | set | 7 | 157 | RCA/Legacy, 82 % ancrés. Versions (« Faith » ×13), lives. OK. |
| 13 | Nora | 948 | H | set | 11 | 947 | DJ nora (Kiosk Radio). 0 % ancrés. Ferme japonaise `QT66x` (« A Song for Every Town in Japan »), arabe, « Bay-Funk ». 200 titres via la veille. |
| 14 | Peter | 885 | H | set | 8 | 885 | Animateur « Minor Mornings - Peter ». Comptines (`CB2CY` « Old Macdonald Had a Farm »), « LOVESONG027 », japonais. |
| 15 | HD | 881 | H | set | 32 | 319 | Faux lien « [HD] » (qualité vidéo) + « HD & FRIENDS @ The Lot Radio ». Le backfill a ramené HD, rappeur de la Bay Area (`USBAE` ×562). Réel mais hors sujet ; **non attrapé par la règle candidate** (ancré par 1 titre). |
| 16 | Drop | 854 | H | set | 8 | 846 | Émission « Drop \| TO-… ». Drop japonais lo-fi (`JPN53` ×399), funk BR. |
| 17 | Authentic Records | 841 | L | veille | 0 | 841* | Label funk présenté comme artiste, 1 seul éditeur (`BCVK9`), 318 « SLOWED/SPEED UP », 416 en featuring. Hors cohorte : importé par la veille d'autres artistes. *Ancré à 100 % par le label lui-même. |
| 18 | Vito | 807 | H | set | 11 | 785 | « Lise & Vito @ The Lot Radio » + Vito (UK). 223 éditeurs, top 3 = 7 %. |
| 19 | Louie Vega | 803 | R | set | 46 | 67 | Vega Records/Nervous, 85 % ancrés. Instrumentales, remixes : versions DJ légitimes. OK. |
| 20 | More | 782 | H | set | 20 | 747 | Faux lien « … & more » (« Dancehall Mix ft … & more », « Warzone … & More »). Fanfare autrichienne, K-pop. |
| 21 | Elle | 761 | H | lib | 0 | 712 | Entré par **1 titre de bibliothèque**. Fiche homonyme de 215 éditeurs (techno, nightcore, coréen). |
| 22 | BLEACH | 747 | H | set | 6 | 746 | Émission « POPPERs On The Radio - BLEACH ». OST de jeu japonais « Corpse Party » (`UKWCY`), rock. |
| 23 | Tiësto | 725 | R | set | 85 | 112 | Musical Freedom/UMG, 77 % ancrés. Remixes (« Lay Low » ×23, « The Tube » ×23). OK. |
| 24 | Arya | 717 | H | set | 12 | 692 | « Arya Podcast NNN ». Comptines indiennes (« Nursery Jingles »), turc, russe. |
| 25 | Future | 690 | R | lib | 9 | 30 | Le rappeur (Epic/Freebandz, 94 % ancrés), entré par la bibliothèque. Les sets liés sont « FUTURE.666 » (DJ techno) : faux lien sans conséquence. OK. |
| 26 | Robert Owens | 688 | R | set | 7 | 192 | House, remixes, 67 % ancrés. OK. |
| 27 | Sanctuary | 676 | H | set | 10 | 669 | Faux lien (« LIFE CLASSICS NN », Breakfast Show). Metal US, chants religieux (« Music for Compline »). |
| 28 | Signal | 671 | H | set | 9 | 614 | « themuddshow x Signal », « Signal 078 ». Chanson bulgare (`BGA33` « 100 Zlatni pesni »). |
| 29 | Glitch | 668 | H | set | 13 | 612 | Mot de genre (« Glitch Podcast », « [Ambient, Glitch, …] »). K-pop, brésilien. |
| 30 | Antidote | 626 | H | set | 51 | 572 | « ANTIDOTE PODCAST » / soirée ANTIDOTE. Metal, rap. |
| 31 | Daydream | 625 | H | set | 5 | 620 | « DAYDREAM w/ MANARA ». « Realign Chakras », C-pop. |
| 32 | Dalida | 621 | R | lib | 0 | 25 | Universal, 96 % ancrés. Lives/rééditions. OK. |
| 33 | Bob Sinclar | 617 | R | set | 16 | 25 | Yellow, 95 % ancrés. Remixes. OK. |
| 34 | Grace | 600 | H | set | 9 | 581 | « House of Rhythm - Grace », « Grace & Ghetto ». 169 éditeurs, 0 % ancrés. |
| 35 | David Morales | 593 | R+ | set | 292 | 84 | Le DJ (DIRIDIM, 73 % ancrés) **mélangé à un homonyme** : chants chrétiens latinos (« Jesus en Ti Confio », « Quiero Ser Tu Discipulo », « Por Mi Familia » ; `USCGH`/`USDY4` = CD Baby). |
| 36 | -M- | 586 | R | set | 9 | 376 | Matthieu Chedid (Parlophone), lives légitimes. Entré par de **faux liens sur le token « M »** (« (M)Wilde Hilde », « H-R(m) », « M&M »). Peu ancré (rééditions) mais 16 éditeurs : à garder. |
| 37 | Vega | 580 | H | set | 11 | 567 | « Pessimist & Vega » (DnB) + « Morales - Vega - Humphries » (= Louie Vega, une autre fiche). 143 éditeurs. |
| 38 | Sunset | 577 | H | set | 15 | 506 | Mot (« Sunset Session », « Afro House - Sunset »). Chanson russe, polonais. |
| 39 | Mamba | 571 | H | set | 9 | 564 | Soirée « MAMBA - date ». Groupe pop finlandais (WM Finland), « Lofi Sleep ». |
| 40 | Etienne Daho | 569 | R | lib | 0 | 48 | Parlophone/Universal, 91 % ancrés. Lives, remasters. OK. |
| 41 | Pure | 568 | H | set | 15 | 561 | « PURE w/ … ». 146 éditeurs. |
| 42 | Endless | 568 | H | set | 7 | 568 | Émission « Endless 041024 ». Black metal norvégien, phonk. 0 % ancrés. |
| 43 | Rea | 567 | H | set | 12 | 554 | « rea @ Kiosk Radio ». Gospel/azéri (`TCAJF`/`TCAJE`). |
| 44 | Get Physical Radio | 565 | S | set | 7 | ~545 | Pseudo-artiste co-crédité sur les titres d'autres artistes. 545 versions « (Mixed - Month YYYY) » des épisodes mensuels « Get Physical Radio by <DJ> ». La clé de série change avec chaque DJ, donc la règle `episode` n'en a eu que 96. Le label s'ancre lui-même (`DEBE7`). |
| 45 | Cerrone | 560 | R | lib | 1 | 7 | Malligator, 98 % ancrés. OK. |
| 46 | DJ Spen | 560 | R | set | 6 | 45 | Quantize, 90 % ancrés. OK. |
| 47 | Komorebi | 555 | H | set | 6 | 531 | « Komorebi Podcast Series ». 88 éditeurs. |
| 48 | Rich | 549 | H | set | 8 | 547 | « Rich & Johnny's Inzane Michigan ». Karaoké allemand, OST coréennes. |
| 49 | Azure | 547 | F | veille | 2 | 544 | Ferme IA **via la veille** (tier 2 par 1 set) : 544 titres 2026, « instrument jazz 2/8/9/15/18 », « Dembow Diamante/Plata ». |
| 50 | Paradise | 545 | H | set | 28 | 533 | Soirée « Paradise with … ». Reprises de Queen (`ES583`), gospel hmong. |
| 51 | Versa | 543 | H | set | 10 | 498 | « Versa - date ». 148 éditeurs. |
| 52 | Björk | 542 | R | lib | 1 | 1 | One Little Independent, 100 % ancrés. OK. |
| 53 | Null | 542 | H | set | 6 | 511 | Découpe « Dev/Null ». Livres audio allemands (« Hörbuch Still », « Kapitel 34 »). |
| 54 | Coop | 524 | H | set | 20 | 518 | Soirée « CoOp Presents ». **Livre audio en 4 langues** (« Kapitel 1: Der neue Mitbewohner », « Chapitre 17: Nevi… »). |
| 55 | The Outsiders | 522 | H | set | 7 | 409 | Émission « The Outsiders w/ Rich Tupica ». Groupe néerlandais des années 60, rap. |
| 56 | T | 522 | H | set | 8 | 506 | Token d'une lettre (« B+T », « Neffa - T », « Die Verfäch[t]er »). |
| 57 | Chris Coco | 521 | R | set | 7 | 82 | Chris Coco Music, 83 % ancrés. OK. |
| 58 | Diplo | 519 | R | lib | 15 | 85 | 77 % ancrés. « SUPER SLOWED » (d00mscrvll) ×18, remixes. OK. |
| 59 | Utopia | 514 | H | set | 32 | 502 | Soirée « Utopia Presents ». Utopia de Todd Rundgren, hardstyle `MXA3V`. |
| 60 | Carlos Perez | 510 | H | set | 10 | 451 | Homonymie avérée : guitariste classique (Lauro, Bach, flûte de Pan), norteño et le vrai DJ techno (B2B K-Style, 10 % ancrés). |
| 61 | Nocturne | 510 | H | set | 6 | 497 | Émission « ⚫️ Nocturne (Épisode 485) ». 148 déjà masqués. |
| 62 | Boris Brejcha | 509 | R | set | 5 | 20 | Harthouse/FCKNG SERIOUS, 93 % ancrés, suivi. OK. |
| 63 | Jeremy Sylvester | 509 | R | set | 17 | 81 | Urban Dubz, 83 % ancrés. « Deep Cover » ×22 (reprises). OK. |
| 64 | Roots | 502 | H | set | 9 | 482 | Émission « Roots & Beats: … ». Groupe de jazz Roots, ferme `QT6x` (« Otona protocol », « MÉMOIRE CHROMATIQUE »). |
| 65 | Mc Magrinho | 498 | FK | veille | 0 | 425 | 465 titres via la veille, 2026, 98 éditeurs, slowed. |
| 66 | Ari | 494 | H | set | 7 | 482 | « Ari &/or Dion @ The Lot Radio ». Gospel coréen, reprises vietnamiennes. |
| 67 | May | 488 | H | set | 10 | 486 | **Le mois de mai** extrait des titres (« 08/May/2020 », « [May.2026] »). |
| 68 | Armand van Helden | 486 | R | set | 14 | 57 | 80 % ancrés. OK. |
| 69 | Crescendo | 486 | H | set | 5 | 482 | « Crescendo w/ … » (Bloop Radio). Thaï, rap. |
| 70 | Hybrid | 484 | R | set | 19 | 119 | Distinctive, 74 % ancrés. Faux liens « hybrid live » sans conséquence. OK. |
| 71 | Cyrus | 477 | H | set | 14 | 445 | « #Superimpositions with Cyrus ». 131 éditeurs. |
| 72 | Joe Morris | 476 | H | set | 9 | 405 | Guitariste de free jazz + DJ deep house + R&B 1946-1953. 12 % ancrés. |
| 73 | Manami | 475 | H | set | 7 | 454 | Vrai DJ (Boiler Room Bristol) noyé dans une **ferme IA** `JPW46`/`GX*` (« AI is Your Bestie? Count Me In », « Get Drunk on the Friction Heat of Paint »). |
| 74 | Paul Johnson | 473 | R+ | lib | 6 | 235 | House de Chicago, plus un autre Paul Johnson (`QZAMM` « Desert Star », « Tallisman »), du karaoké ×12, des reprises. 31 % ancrés. |
| 75 | John Martyn | 473 | R | lib | 1 | 109 | UMC, 70 % ancrés. Lives, sessions BBC. OK. |
| 76 | Moe | 472 | H | set | 26 | 470 | Animateur « moe. » (Breakfast Show). Le groupe moe. (jam band, lives ×93) + rap. 0 % ancrés. |
| 77 | Sami | 461 | H | set | 7 | 448 | « HI LIFE Monday w/ Sami ». Rap polonais. |
| 78 | The End | 456 | H | set | 13 | 427 | Lieu (« The End, Londra ») et locution (« at the End of the Universe »). Livre audio allemand « THE END - DIE NEUE WELT » (75 « Teil/Kapitel »). |
| 79 | mani | 455 | H | set | 9 | 449 | « Hypnotic Funk w/ MANI ». Contes tamouls pour enfants. |
| 80 | Lost Frequencies | 448 | R | set | 15 | 27 | Armada, 93 % ancrés. Remixes. OK. |
| 81 | Vince Watson | 447 | R | set | 9 | 12 | Everysoul, 96 % ancrés. OK. |
| 82 | Gettoblaster | 442 | R | set | 34 | 82 | 72 % ancrés. OK. |
| 83 | Synergy | 440 | H | set | 17 | 337 | Série « SYNERGY 063: DJ FEMMÉ ». Synergy de Larry Fast, japonais `TCJPx`. 22 % ancrés : **non attrapé par la règle candidate**. |
| 84 | ALBERTØ | 435 | H | set | 5 | 415 | « Sound Of The Underground w/ Alberto ». Fiche Deezer « Alberto » générique. |
| 85 | Tokyo | 434 | H | set | 23 | 434 | **Lieu** : « Boiler Room: Tokyo », « Womb, Tokyo ». 0 % ancrés. |
| 86 | MIchi | 432 | H | set | 17 | 412 | Animatrice « open shades - michi ». « Michi Mix 1-7 », edits. |
| 87 | West | 431 | H | set | 8 | 409 | Soirée « Future Intel x WEST ». 126 éditeurs. |
| 88 | Harry Romero | 430 | R | set | 6 | 22 | 89 % ancrés. OK. |
| 89 | Chameleon | 424 | H | set | 8 | 406 | Série « chameleon #93 ». Relax (« Japanese Zen Mood »). |
| 90 | Mc MN | 423 | FK | veille | 0 | 369 | 411 titres via la veille, 2026. |
| 91 | RC | 418 | H | set | 15 | 401 | Série « RC:030 Faro ». 146 éditeurs. |
| 92 | André Popp | 415 | R | lib | 0 | 211 | Universal, 48 % ancrés. Rééditions (« Original Mix » `DEKB7`). Garder. |
| 93 | Gai Barone | 415 | R | set | 31 | 93 | 72 % ancrés. OK. |
| 94 | Rhythm | 415 | H | set | 7 | 411 | Mot (« Rhythm & Sound », « Rhythm & Grime »). 0 % ancrés. |
| 95 | Kevin McKay | 414 | R | lib | 6 | 9 | Glasgow Underground, 96 % ancrés. OK. |
| 96 | James | 412 | R | set | 11 | 132 | Le groupe britannique (EMI, 67 % ancrés). Faux liens (« Great Southern Lands w/ James W ») sans conséquence. OK. |
| 97 | Todd Terry | 405 | R | set | 13 | 10 | 89 % ancrés. OK. |
| 98 | Mouloudji | 405 | R | lib | 0 | 334 | Universal, rééditions, 17 % ancrés mais 9 éditeurs. Garder. |
| 99 | Hud | 403 | H | lib | 0 | 399 | **1 titre de bibliothèque** relié à une fiche homonyme : zikir et prières malaisiennes, gallois, rap. 0 % ancrés. |
| 100 | Slam | 403 | R | set | 47 | 5 | Soma, 97 % ancrés. OK. |

## 6. Ampleur au-delà du top 100

- **Tier 1 de la cohorte** : 3 880 membres. Pour 992 d'entre eux, le seul signal est d'avoir au moins 3 sets en 12 mois, avec au plus 5 titres au catalog (ni bibliothèque, ni like, ni suivi). C'est la population exposée aux faux liens.
- **485 de ces 992 ont été backfillés**, pour **54 912 titres** visibles ; 155 en ont plus de 100.
- Parmi eux, ceux qui ont un nom d'un seul mot : 620 membres, 320 backfillés, 44 840 titres.
- Pour mémoire, le backfill compte au total 168 314 titres visibles.

**Test de la règle candidate d'hier** (≥ 100 titres du backfill, < 20 % ancrés, ≥ 30 éditeurs), comparée au classement manuel :

| | Résultat |
|---|---|
| Homonymes attrapés | 56 / 58 (~32 000 titres) ; ratés : HD (ancré par 1 titre), Synergy (22 % ancrés) |
| Fermes attrapées | 2 / 3 (~2 350 titres) ; ratée : Azure (veille, pas backfill) |
| Vrais artistes touchés | **0 / 34** |
| Hors de portée | funk BR, Authentic Records, Get Physical Radio (veille ou label, pas backfill) |

Sur toute la base (mesure d'hier), cette règle donne 172 artistes et ~57 000 titres.

## 7. Constats annexes

1. **La veille tronque probablement les albums à 25 titres.** `_fetch_album_tracks` (`server/workers/tasks/artists.py:2861`) lit le tracklist intégré à `/album/{id}`, que Deezer semble limiter à 25 titres. Le plafond `ARTIST_ACTIVITY_MAX_TRACKS_PER_RELEASE = 40` n'est donc jamais atteint. Indice : 824 albums non backfillés ont exactement 25 titres liés, contre 1 seul à plus de 25. C'est une perte de titres, pas du bruit. À confirmer sur un album réel de plus de 25 titres.
2. **52 % des titres du backfill n'ont pas de date de sortie**, contre 25 % ailleurs, et autant n'ont pas de genre. Le backfill ne reporte pas `release_date` depuis l'album.
3. **Fuite résiduelle de la règle `episode`** :
   - « ASOT 950 – Episode 950 (Part 1/2) » (32 titres chez Armin) : la mention « (Part #) » isole la clé, qui n'a que 2 albums ;
   - « Get Physical Radio by <DJ> » : une clé différente par DJ, 545 titres « (Mixed - Month YYYY) ».
4. **Featuring massif en funk BR** : MC GW, Mc Magrinho et Mc MN apparaissent en co-artiste sur des centaines de titres de DJ funk. Le chiffre affiché sur leur carte additionne leurs propres titres et ces co-crédits.

## 8. Pistes, à arbitrer ensuite

Je ne tranche pas ici. Pour chaque piste : ce qu'elle couvre, et sa limite.

| Piste | Couvre | Limite ou risque |
|---|---|---|
| **A. Règle de masquage `homonym_backfill`** (titres du backfill non ancrés, pour un artiste avec ≥ 100 titres de backfill, < 20 % ancrés, ≥ 30 éditeurs) | ~57 000 titres, 56/58 homonymes du top 100, 0 vrai artiste touché | Rate HD et Synergy ; ne traite ni la veille ni les labels ; laisse l'artiste homonyme visible avec ses quelques titres ancrés. |
| **B. Corriger le lien artiste ↔ set** (refuser nom d'émission avant « w/ », « with », « Podcast », « presents », « # » ; mois, lieux, expressions de genre, tokens d'une lettre, « & more », « &/or ») | La cause : stoppe l'entrée de nouveaux homonymes | Ne nettoie pas l'existant ; il faudra aussi délier les faux liens actuels, ce qui fera baisser la cohorte. |
| **C. Garde dans le backfill** (refuser ou limiter une fiche Deezer à forte diversité d'éditeurs et faible ancrage) | Empêche la récidive au prochain backfill | Concerne un outil local déjà passé. |
| **D. Garde dans la veille** (ne pas importer pour un artiste peu ancré, ou n'importer que les titres d'un éditeur ancré) | Coupe le flux quotidien (~800 titres/mois via les homonymes du top 100, plus les fermes) | Change le comportement d'un worker en prod. |
| **E. Retirer la protection « lié à un set » pour un artiste peu ancré** | Permet de masquer l'artiste homonyme lui-même | Dépend de B (sinon on masque des DJ réels mal reliés). |
| **F. Compléter `episode`** (« Part # » dans la clé ; série « <émission> by <DJ> » ; « (Mixed - Month YYYY) ») | ASOT 950, Get Physical Radio | Petit volume (~600 titres). |
| **G. Funk BR et labels** (ajouter MC GW, Mc Magrinho, Mc MN, Authentic Records au périmètre `farm_fort`, ou une règle « label en artiste ») | ~2 500 titres | La veille les réimportera si D n'est pas fait. |
| **H. Lier la bibliothèque à la bonne fiche** (Elle, Hud) | 2 cas dans le top 100 | Rare, traitable au cas par cas. |

Les vrais artistes (§5, catégorie R) n'appellent aucune action : leur volume est normal.

## Annexes

Fichiers de travail, hors dépôt, dans le scratchpad de la session `303b17b6…/scratchpad/top100/` :
- `artists.sql`, `tracks.sql`, `checks.sql`, `checks2.sql` : requêtes en lecture seule ;
- `artists.csv`, `tracks.csv` : extraction des 100 artistes et de leurs 63 758 titres ;
- `profile.py`, `profiles.txt` : profils générés ;
- `notes.md` : notes de relecture brutes, artiste par artiste ;
- `classes.csv`, `per_artist.csv` : classement et chiffres par artiste.
