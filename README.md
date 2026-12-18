# Klimaat MPC

Zelflerende *model predictive control* voor airco (warmtepomp) + CV in Home Assistant, per kamer.

- **Leert per kamer**: warmteverlies, zonnewarmte per windrichting, interne warmte, airco-capaciteit
  afhankelijk van buitentemperatuur, regelsnelheid, en vooral **welke airco-instelling welke
  kamertemperatuur oplevert** (20 → 21, 16 → 18,5 …), apart voor verwarmen en koelen.
- **Plant 30 uur vooruit** (stappen van 15 min) met weersverwachting (OpenWeatherMap of elk ander
  weer-entity), zonne-opbrengst (zelflerend uit bewolking + zonnestand), dynamische stroomprijs en
  gasprijs.
- **Weinig gepiep**: de airco wordt alleen aangepast bij schemawissels (de dagstart eventueel
  vervroegd om voor te verwarmen/koelen; de dagtemperatuur blijft altijd staan tot de nacht begint),
  bij thuis/weg, vakantie, override, en één keer bij een grote afwijking (ruime hysterese, minimale
  tijd ertussen). Standaard ±2 wijzigingen per dag.
- **Teruglevering met datum**: de waarde van teruggeleverde stroom wisselt automatisch op een
  datum (bijv. einde saldering 1-1-2027: daarna vergoeding min terugleverkosten).
- **Airco alleen op verwarmen of koelen**, nooit op de eigen auto-stand. Een kamer op *Automatisch*
  heeft een bereik (bijv. 21–23 °C): de airco verwarmt tot de ondergrens en schakelt pas naar koelen
  als het warmer wordt dan de bovengrens (bezoek, zon), en terug naar verwarmen als het weer onder de
  ondergrens zakt.
- **CV springt bij** als de airco op vol vermogen draait en de kamer toch niet warmer wordt, of wordt
  primair onder een in te stellen buitentemperatuur. De CV mag vrij schakelen.
- **Zonne-buffer**: bij verwacht zonne-overschot mag de MPC (max. één keer per dag) de kamer iets
  extra opwarmen/koelen om eigen stroom op te slaan in de woning.
- **Zonne-buffer bij afwezigheid**: de MPC leert uit de aanwezigheidssensor hoe laat jullie
  meestal thuiskomen (zelfde weekdag, bij de eerste start uit de HA-geschiedenis van 6 weken).
  Zijn jullie overdag weg en is er zonne-overschot, dan brengt hij het huis met eigen stroom alvast
  naar de dagtemperatuur (of koelt voor), zodat de airco bij thuiskomst weinig of niets hoeft. Hij
  rekent af tegen de waarde van terugleveren: na de saldering (2,5 ct) loont dat bijna altijd,
  met saldering nauwelijks. Zonder zon wordt er voor een *verwachte* thuiskomst niet met netstroom
  voorverwarmd. Schakelaar *Thuiskomst verwachten*.
- **Koelgrens volgt de buitentemperatuur:** op hete dagen gaat de bovengrens omhoog (standaard
  +0,5 °C per graad dat het buiten warmer wordt dan 26 °C, tot max. 26 °C), dus bij 30 °C buiten
  koelt hij tot 25 i.p.v. 23. Per kamer aan/uit en instelbaar; een override blijft zoals ingesteld.
- **Constant draaien (optioneel, per kamer):** overdag, zodra de kamer op temperatuur is (bijv. direct
  na het voorverwarmen), zet MPC de airco op een vaste stand (standaard heat 23 °C) met een vaste
  ventilator (standaard *low*). De airco draait dan rustig door in plaats van aan/uit te schakelen met
  wisselende snelheden. MPC **onthoudt** elk uur dat de kamer stabiel bleef welke stand dat deed, bij
  welke buitentemperatuur en zon, en begint de volgende keer (ook volgend jaar) direct met de stand die
  bij dat weer werkte; onbekend weer wordt afgeleid uit wat hij al weet. **Bijregelen** in stappen van
  0,5 °C: hij kijkt naar de afwijking én de trend (waar is de kamer over 45 min?) en grijpt pas in als
  die buiten ±0,25 °C dreigt te komen, minstens 10 min achter elkaar, en niet binnen 40 min na de
  vorige wijziging. Een duidelijk verkeerde stand wordt in één keer rechtgezet (tot 1,5 °C); draait hij
  terug, dan ligt de juiste stand tussen twee standen in en wordt de band iets ruimer (minder piepjes).
  Bij >1 °C afwijking (CV, bezoek, deur open), 's avonds, bij een override of handmatige bediening gaat
  hij terug naar normaal (ventilator auto) en start later vanzelf opnieuw. Uitzetten (schakelaar *Constant draaien* of de knop *Uit* op de
  kamerkaart) = direct terug naar het normale gedrag. Tijdens constant draaien leert MPC geen
  airco-afwijking (die stand zegt niets over de normale regeling).
  **Bij koelen** werkt het als spiegelbeeld: een vaste lage stand (standaard cool 20 °C, *Laagste stand
  bij koelen*) met zo laag mogelijke ventilator, een apart geheugen voor koelen, en de minst koelende
  stand mag op de koelgrens zelf liggen (de sensor van de airco hangt hoog en meet warmer).
- **Opwarmen / afkoelen:** ligt de kamer bij het begin van de dag nog ver van de gewenste temperatuur
  (≥0,6 °C), dan draait de airco eerst op de hoogste (verwarmen, 23 °C) of laagste stand (koelen,
  20 °C) met ventilator auto, tot de kamer er bijna is; daarna neemt Constant draaien het over.
- **Geleerde COP:** uit het gemeten airco-verbruik leert MPC de COP, apart voor verwarmen en koelen,
  per ventilatorstand en buitentemperatuur. Het plan gebruikt die alleen met *Geleerde COP gebruiken*.
- **Vrij zweven:** het plan voorspelt ook hoe de kamer zich zónder airco ontwikkelt (alleen buiten +
  zon). Blijft hij de rest van de periode (max. 3 uur) vanzelf binnen de grenzen, dan gaat de airco
  uit; nadert de kamer een grens, dan gaat hij weer aan (verwarmen bij de onder-, koelen bij de
  bovengrens). Telt niet als wijziging; daarna minstens een uur geen nieuwe poging. Per kamer uit te
  zetten (*Uit als het huis vanzelf op temperatuur blijft*).
- **Weekschema:** standaard hoort de avond bij de volgende dag: vrijdagavond krijgt de eindtijd van
  het weekend, zondagavond die van de werkdagen (per kamer uit te zetten).
- **Nacht/afwezig met "MPC mag airco uitzetten":** is de kamer warmer dan het geplande nachtniveau, dan
  gaat de airco echt **uit** (hij zou anders alleen stand-by staan) en pas weer aan op dat niveau zodra
  de kamer daar is. Dat bespaart, en juist in die uit-periode leert MPC hoe snel het huis afkoelt.
- **Airco-verbruik uit de P1-meter (geschat):** heeft de airco geen eigen vermogensmeter maar is er een
  P1-meter (*Netvermogen*), dan schat MPC het airco-verbruik als *verbruik huis − rest van het huis*.
  Die rest (stand-by, koelkast …) leert hij per uur uit momenten dat de airco uit staat, en 's nachts
  ook uit de stille momenten waarin de airco even pauzeert. Terwijl een grote verbruiker draait (stel
  bij *Grote verbruikers* bijv. de status van de vaatwasser in) wordt niet geschat; een uitschieter
  boven wat de airco kan trekken (waterkoker) telt niet mee. Alleen betrouwbare schattingen ('s nachts,
  of kort na een uit-periode) gaan naar het leren: daarmee ziet MPC wanneer de airco echt draait en hoe
  hard. Sensor *Airco-vermogen (geschat uit P1)* met kwaliteit als attribuut. Een multi-split telt als
  één verbruiker; staan twee binnenunits tegelijk aan, dan krijgt geen van beide kamers de schatting.
- **HomeKit-klaar**: per kamer een `climate`-entiteit met Uit / Verwarmen / Koelen / Automatisch
  ("houd tussen 21 en 23"), ventilatorsnelheid, zwenken en ventilatormodus (gespiegeld van de airco),
  vochtigheid. Een temperatuur of bereik instellen vanuit HomeKit = override van 1 uur (instelbaar).
  Annuleren kan met de schakelaar *Override* van de kamer (ook in HomeKit) of met *✕ annuleren* op
  het dashboard (knop *Stoppen* op de kamerkaart). MPC doet zelf niets met de ventilator: die blijft op
  automatisch. Zet je hem via HomeKit op een andere stand, dan gaat hij na de override-tijd (of bij
  *Stoppen*) terug naar automatisch.
- **Observeermodus** (standaard): alles wordt berekend en geleerd, en in het logboek staat wat de
  MPC *zou* doen. Met één knop (*Actief regelen*) neemt hij het over.
- **Dashboard** in de zijbalk (*Klimaat*): overzicht per verdieping, analyse met grafieken
  (gemeten, doelen, airco-instelling, buiten, voorspelling plan + voorspelling bij huidige
  instelling, comfortband, zon, verbruik, prijs, vochtigheid), plan, bevindingen, logboek en alle
  instellingen, plus een tab *Uitleg*. Kamers staan onder hun verdieping; kamers zonder airco/CV
  zijn standaard verborgen. Grafieken werken als het vermogensprofiel van het energie-dashboard: slepen = inzoomen op
  een periode, schuifbalk eronder, muis erboven = waarden, dubbelklik = terug; op de telefoon knijpen =
  zoomen, tik = waarden (blijven staan), dubbeltik = terug; 24 u / 48 u / 7 dagen en terugbladeren door de opgeslagen geschiedenis. Tik op de tegels
  Buiten / Zon / Stroomprijs voor de verwachting.
- **Vakantie met thuiskomst**: vul in wanneer je terug bent; de MPC zorgt dat het huis dan op
  temperatuur is (en koelt niet voor als het buiten vanzelf koeler wordt) en zet vakantie daarna zelf
  uit. Tijdens vakantie wordt standaard niet gekoeld.
- **Kamer die alleen koelt** (bijv. slaapkamer): het schema is dan de comfortperiode (mag over
  middernacht, bijv. 22:30–07:00); daarbuiten, afwezig of op vakantie mag het warm worden.

## Installatie (HACS)

1. Zet deze map als repository op GitHub. HACS kan geen privé-repositories lezen, dus de repository
   moet openbaar zijn. Hij staat daarmee niet in de standaard-HACS-winkel; alleen wie de URL kent,
   voegt hem toe.
2. HACS → ⋮ → *Aangepaste repositories* → URL van je repo, type **Integratie**.
3. Installeer *Klimaat MPC* en herstart Home Assistant.
4. *Instellingen → Apparaten & diensten → Integratie toevoegen → Klimaat MPC*.
   Kies weer, buitentemperatuur, aanwezigheid, prijs, PV-vermogen en eventueel netvermogen (alles
   optioneel).
5. *Configureren → Kamer koppelen*: kies per kamer de airco, CV-thermostaat/-schakelaar,
   temperatuur- en vochtigheidssensor, optioneel vermogensmeter en raamsensor. Kamers komen uit je
   HA-ruimtes en zijn gesorteerd op verdieping. Kamers zonder airco/CV worden alleen uitgelezen.

### HomeKit
Neem in je HomeKit Bridge de entiteiten `climate.klimaat_<kamer>` en `switch.klimaat_<kamer>_override`
op (en niet de airco zelf). Ventilatorsnelheid, zwenken en de automatische ventilatorstand verschijnen
automatisch als de airco ze ondersteunt (zwenken en ventilatormodus staan onder het tandwiel).
Na een update met nieuwe functies onthoudt de Woning-app soms de oude knoppen: voer dan in HA de
actie `homekit.reset_accessory` uit voor `climate.klimaat_<kamer>`.

## Hoe het leert

| Wat | Wanneer geleerd |
|---|---|
| Warmteverlies, zon (oost/zuid/west), interne warmte | als de airco stilstaat (nacht, zon, uit) |
| Instelling → werkelijke temperatuur | stabiele periodes (≥ 90 min zelfde instelling, temp. stabiel, airco actief) |
| Max. verwarm-/koelsnelheid vs. buitentemp. | airco vol aan, ver van doel |
| Regelsnelheid, start-hysterese | in de regelband / bij aanslaan |
| CV-bijdrage | als de CV brandt |
| Zonnepaneel-opbrengst per uur van de dag | elk 5 minuten uit PV-vermogen vs. geschatte instraling |
| Basislast huis per uur | met netsensor + PV-sensor |

De nauwkeurigheid wordt continu gemeten: elke planning legt voorspellingen voor +1, +3 en +6 uur
vast en vergelijkt die later met de meting (*Voorspelfout 1 uur* en de analysepagina).

**Tip:** het model wordt veel beter als de airco `hvac_action` (verwarmt/koelt/stand-by) doorgeeft,
of als je een vermogensmeter van de airco koppelt. Zonder één van beide kan het niet zien wanneer
de airco echt draait.

## Entiteiten per kamer
`climate` (HomeKit), *Override* (schakelaar; uitzetten = annuleren), dag-/nacht-temperatuur,
bovengrens overdag, max. temperatuur nacht/afwezig, dagschema werkdag/weekend (`time`),
CV-strategie, gedrag nacht/afwezig, *Meeregelen*, sensoren voor doel, MPC-airco-instelling,
voorspelling 1 u/3 u, volgende actie (+ tijd), reden, voorspelfout, geleerde offset, afkoeling,
gepland verbruik.

Algemeen: *Actief regelen*, *Vakantiemodus*, *Zonne-buffer*, *Thuiskomst verwachten*, vakantie-temperaturen, override-duur,
status, PV-verwachting komend uur / 24 uur, geschatte instraling.

## Testen zonder Home Assistant
`tests/test_core.py` (leren + plannen tegen een gesimuleerd huis) en `tests/test_closed_loop.py`
(4 dagen regelen in gesloten lus) draaien met gewone Python:

```
python tests/test_core.py
python tests/test_closed_loop.py
```

`tests/panel_mock.html` toont het dashboard met nepdata, via een willekeurige lokale webserver
vanuit de repo-map.

## Testen in Home Assistant met een nep-huis (`klimaat_sim`)
`extras/klimaat_sim` is een virtueel huis: twee kamers (woonkamer met airco + CV,
slaapkamer met airco), buitentemperatuur, zon, PV, net, stroomprijs met verwachting en een
weer-entiteit met uurverwachting. De nep-airco haalt bewust niet precies zijn instelling, zodat je
kunt zien dat Klimaat MPC het verschil leert. Voeg *Klimaat Sim* toe, koppel in Klimaat MPC alleen
de *Sim*-entiteiten, en er wordt niets echts aangestuurd. Verwijder de integratie als je klaar bent.
Hij zit bewust niet in HACS (HACS staat één integratie per repository toe): kopieer
`extras/klimaat_sim` handmatig naar `/config/custom_components/`.
