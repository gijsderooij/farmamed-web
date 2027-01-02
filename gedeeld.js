// gedeeld.js — Gedeelde front-end logica voor de Balie-herbouw
//
// Kandidatenzoek, vergelijkingstabel, order-aanmaak-flow en medicijn-matching,
// geëxtraheerd uit emails.html zodat emails.html EN het nieuwe index.html
// (Balie) exact dezelfde, al beproefde logica gebruiken — geen tweede kopie
// die uit de pas kan gaan lopen (zoals eerder gebeurde met _normaliseer_telefoon
// en de twee recept-uitlees-prompts).
//
// Laden: <script src="gedeeld.js"></script> vóór de eigen inline <script> van
// de pagina, zodat onclick="..."-attributen in gegenereerde HTML deze functies
// als globals kunnen vinden.
//
// Twee functies zijn hier bewust verruimd t.o.v. het origineel in emails.html,
// zonder het gedrag in emails.html zelf te veranderen:
//   - prefillOrderVelden(): het stuk dat 'huidigeEmail' leest (e-mailadres-
//     suggestie op basis van de afzender) is nu typeof-geguard, zodat deze
//     functie ook buiten emails.html (waar 'huidigeEmail' niet bestaat) veilig
//     aanroepbaar is — de rest van de prefill-logica blijft ongewijzigd werken.
//   - _bouwOrderPayload(overrides): accepteert nu een optioneel overrides-
//     object. Zonder argument is de payload identiek aan voorheen (bron:
//     'email' + huidige e-mail-uid/onderwerp). Balie kan straks bijv.
//     _bouwOrderPayload({ bron: 'balie', email_uid: '', email_onderwerp: '' })
//     aanroepen zonder dat 'email' hard de standaard blijft voor elke stroom.
//
// Bewust NIET meeverhuisd (blijft voorlopig in emails.html):
//   - bevestigOrderAanmaak(): ondanks de eerdere classificatie als 'gedeeld'
//     is dit bij nader inzien stevig emailflow-specifiek (zetStap(5),
//     huidigeEmail, huidigeBijlageIndex, downloadReceptEmail(),
//     genereerSmartHubJsonEmail(), de 'email_'-sleutel in slaWerklijstStatusOp).
//     Het generieke stuk (POST naar /api/maak-order + foutafhandeling) is nog
//     te vervlochten met die e-mail-specifieke UI-acties om dit nu veilig te
//     knippen. Bij de Balie-rebuild (stap 3) kan Balie een eigen, kleinere
//     bevestigOrderAanmaak() krijgen die dezelfde _bouwOrderPayload()/
//     /api/maak-order gebruikt — dan wordt pas duidelijk of er alsnog een
//     gedeeld kernstuk uit te trekken valt.
//   - kiesKandidaat() (de niet-bijlage-variant): roept zetStap(3) aan, een
//     wizard-stap-concept van emails.html. De bijlage-variant
//     (kiesKandidaatBijlage) staat wél hieronder, want die stuurt geen
//     wizard-stap aan en wordt ook door Balie's upload-scherm gebruikt.

  // --- Haalt volledig dossier + orders op voor een gekozen kandidaat en bouwt de HTML (puur, zet niks zelf) ---
  // Gebruikt exact dezelfde /api/patient/{id} als de patiëntenpagina (bewezen werkend).
  // --- Gecontroleerd assortiment: één centrale lijst, gebruikt om het
  // medicijn-dropdown telkens vers in de vergelijkingstabel te bouwen. ---
  const MEDICIJN_OPTIES = [
    ['', '— Kies medicijn', null],
    ['Amitriptyline crème 5% (SAW-crème)', 'Amitriptyline 5% SAW crème 30g', 'Amitriptyline'],
    ['Amitriptyline crème 5% in DMSO 50% (SAW-crème)', 'Amitriptyline 5% in DMSO 50% SAW', 'Amitriptyline'],
    ['Amitriptyline crème 10% (SAW-crème)', 'Amitriptyline 10% SAW crème 30g', 'Amitriptyline'],
    ['Amitriptyline crème 10% in DMSO 50% (SAW-crème)', 'Amitriptyline 10% in DMSO 50% SAW 30g', 'Amitriptyline'],
    ['Baclofen crème 5% (SAW-crème)', 'Baclofen 5% SAW crème 30g', 'Baclofen'],
    ['Baclofen 5% / Fenytoïne 5% (SAW-crème)', 'Baclofen 5% / Fenytoïne 5% SAW crème 30g', 'Baclofen'],
    ['Clonidine crème 0,1% (SAW-crème)', 'Clonidine 0,1% SAW crème 30g', 'Clonidine'],
    ['Clonidine crème 0,2% (SAW-crème)', 'Clonidine 0,2% SAW crème 30g', 'Clonidine'],
    ['Fenytoïne crème 5% (SAW-crème)', 'Fenytoïne 5% SAW crème 30g', 'Fenytoïne'],
    ['Fenytoïne crème 10% (SAW-crème)', 'Fenytoïne 10% SAW crème 30g', 'Fenytoïne'],
    ['Fenytoïne crème 20% (SAW-crème)', 'Fenytoïne 20% SAW crème 30g', 'Fenytoïne'],
    ['Gabapentine crème 10% (SAW-crème)', 'Gabapentine 10% SAW crème 30g', 'Gabapentine'],
    ['Ketamine crème 10% (SAW-crème)', 'Ketamine 10% SAW crème 30g', 'Ketamine'],
    ['Ketamine crème 10% in SAW (SAW-crème)', 'Ketamine 10% in SAW crème', 'Ketamine'],
    ['Tretinoïne crème 0.02% FNA - tegen huidveroudering (30 gram)', 'Tretinoïne 0,02% SAW crème', 'Tretinoïne'],
    ['Tretinoïne crème 0.05% FNA - tegen huidveroudering (30 gram)', 'Tretinoïne 0,05% SAW crème', 'Tretinoïne'],
    ['Tretinoïne crème 0.1% FNA - tegen huidveroudering (30 gram)', 'Tretinoïne 0,1% SAW crème', 'Tretinoïne'],
    ['Proefbehandeling pijnstillende crèmes SAW Kopsky', 'Proefbehandeling SAW Kopsky', 'Proefbehandeling'],
    ['Proefbehandeling pijnstillende crèmes SAW V02', 'Proefbehandeling SAW V02', 'Proefbehandeling'],
    ['Isoso in Lidocaine', 'Isoso in Lidocaine', 'Overig'],
    ['Oxybutynine', 'Oxybutynine', 'Overig'],
    // Tadalafil en LDN: eigen groepen i.p.v. 'Overig' nu er per dosering een
    // aparte, canonieke database-rij bestaat (gesynct via sync_permutaties.py
    // op 3 okt 2026) — de 'waarde' hieronder is bewust zo gekozen dat het
    // eerste woord + de 'Xmg'-token overeenkomt met de canonieke naam in de
    // database, nodig voor de woord-overlap-matching in _vindPermutaties().
    ['Tadalafil 5mg tabletten op recept (Sandoz)', 'TADALAFIL TABLET FILMOMHULD SAW 5MG', 'Tadalafil'],
    ['Tadalafil 10mg tabletten op recept (Sandoz)', 'TADALAFIL TABLET FILMOMHULD SAW 10MG', 'Tadalafil'],
    ['Tadalafil 20mg tabletten op recept (Sandoz)', 'TADALAFIL TABLET FILMOMHULD SAW 20MG', 'Tadalafil'],
    ['LDN (Naltrexon Low Dose) 0,5mg capsules', 'LDN SAW CAPSULE 0.5MG', 'LDN'],
    ['LDN (Naltrexon Low Dose) 1,0mg capsules', 'LDN SAW CAPSULE 1.0MG', 'LDN'],
    ['LDN (Naltrexon Low Dose) 1,5mg capsules', 'LDN SAW CAPSULE 1.5MG', 'LDN'],
    ['LDN (Naltrexon Low Dose) 2,0mg capsules', 'LDN SAW CAPSULE 2.0MG', 'LDN'],
    ['LDN (Naltrexon Low Dose) 2,5mg capsules', 'LDN SAW CAPSULE 2.5MG', 'LDN'],
    ['LDN (Naltrexon Low Dose) 3,0mg capsules', 'LDN SAW CAPSULE 3.0MG', 'LDN'],
    ['LDN (Naltrexon Low Dose) 4,5mg capsules', 'LDN SAW CAPSULE 4.5MG', 'LDN'],
    ['LDN (Naltrexon Low Dose) druppels 5mg/ml', 'LDN SAW DRUPPELS 5MG/ML - 10ML', 'LDN'],
  ];

  function _bouwMedicijnSelectHtml(id, geselecteerdeWaarde, onchangeAttr) {
    let laatsteGroep = null;
    let opties = '';
    let matchGevonden = false;
    for (const [waarde, label, groep] of MEDICIJN_OPTIES) {
      if (groep !== laatsteGroep) {
        if (laatsteGroep !== null) opties += '</optgroup>';
        if (groep !== null) opties += `<optgroup label="${groep}">`;
        laatsteGroep = groep;
      }
      const geselecteerd = waarde === geselecteerdeWaarde ? (matchGevonden = true, ' selected') : '';
      opties += `<option value="${waarde.replace(/"/g,'&quot;')}"${geselecteerd}>${label}</option>`;
    }
    if (laatsteGroep !== null) opties += '</optgroup>';
    // Geen van de vaste opties komt letterlijk overeen met de gekozen
    // (links/database- of rechts/uitgelezen) waarde — toon 'm toch als extra
    // optie, i.p.v. stilzwijgend terug te vallen op de lege placeholder of een
    // geraden 'best passende' optie. De samenvatting en de order moeten
    // precies tonen/gebruiken wat links of rechts stond, niet een gok.
    if (!matchGevonden && geselecteerdeWaarde) {
      opties = `<option value="${geselecteerdeWaarde.replace(/"/g,'&quot;')}" selected>${geselecteerdeWaarde} (afwijkend)</option>` + opties;
    }
    return `<select id="${id}" class="veld-input" style="width:100%;" onchange="${onchangeAttr}">${opties}</select>`;
  }

  // Eenheid-label per eenheid_type (medicijnen.eenheid_type, via
  // sync_permutaties.py) — tube toont gram, tablet toont tabletten, flacon
  // toont flacon(s). Onbekend/ontbrekend type valt terug op gram (de oude,
  // impliciete default van vóór eenheid_type bestond).
  function _eenheidLabel(eenheid_type) {
    if (eenheid_type === 'tablet') return 'tabletten';
    if (eenheid_type === 'flacon') return 'flacon(s)';
    return 'gram';
  }

  // --- Hoeveelheid-dropdown: alleen de toegestane D/-waarden voor het
  // GESELECTEERDE medicijn (in gram bij tube, totaal-aantal bij tablet).
  // Is er geen permutatiedata voor dit medicijn (nog niet gesynct), dan
  // valt de aanroeper terug op een vrij tekstveld — zie bouwRadioRij. ---
  function _bouwHoeveelheidSelectHtml(id, geselecteerdeWaarde, permutaties, onchangeAttr) {
    const eenheid = _eenheidLabel(permutaties.eenheid_type);
    let opties = '';
    let matchGevonden = false;
    for (const h of permutaties.hoeveelheden) {
      const waarde = `${h} ${eenheid}`;
      const geselecteerd = waarde === geselecteerdeWaarde ? (matchGevonden = true, ' selected') : '';
      opties += `<option value="${waarde}"${geselecteerd}>${waarde}</option>`;
    }
    // De huidige waarde komt niet voor in de toegestane lijst (bijv. uit een
    // oude order of afwijkend recept) — toon 'm toch, als extra optie, i.p.v.
    // 'm stilzwijgend te vervangen door de eerste toegestane waarde.
    if (!matchGevonden && geselecteerdeWaarde) {
      opties = `<option value="${geselecteerdeWaarde}" selected>${geselecteerdeWaarde} (afwijkend)</option>` + opties;
    } else if (!geselecteerdeWaarde) {
      // Niets uitgelezen — expliciet een lege placeholder tonen, anders kiest
      // de browser zelf stilzwijgend de EERSTE toegestane hoeveelheid, wat
      // eruitziet als een (foutief) uitgelezen waarde terwijl er niets is.
      opties = `<option value="" selected>— geen hoeveelheid uitgelezen —</option>` + opties;
    }
    return `<select id="${id}" class="veld-input" style="width:100%;" onchange="${onchangeAttr}">${opties}</select>`;
  }

  // --- Gebruik-dropdown: de toegestane S/-codes voor het geselecteerde
  // medicijn, plus altijd 'Anders, nl:' met een vrij tekstveld erachter
  // (net als in het AIS). ---
  const _GEBRUIK_ANDERS_WAARDE = '__anders__';
  function _bouwGebruikSelectHtml(selectId, tekstId, geselecteerdeWaarde, permutaties, naamGroep) {
    let opties = '';
    let matchGevonden = false;
    if (!geselecteerdeWaarde) {
      // Niets uitgelezen — expliciet een lege placeholder tonen, anders kiest
      // de browser zelf stilzwijgend de EERSTE toegestane gebruiksaanwijzing,
      // wat eruitziet als een (foutief) uitgelezen waarde terwijl er niets is.
      opties += `<option value="" selected>— geen gebruiksaanwijzing uitgelezen —</option>`;
    }
    for (const g of permutaties.gebruik_opties) {
      const geselecteerd = g.code === geselecteerdeWaarde ? (matchGevonden = true, ' selected') : '';
      opties += `<option value="${g.code.replace(/"/g,'&quot;')}"${geselecteerd}>${g.code}</option>`;
    }
    const andersGeselecteerd = !matchGevonden && geselecteerdeWaarde ? ' selected' : '';
    opties += `<option value="${_GEBRUIK_ANDERS_WAARDE}"${andersGeselecteerd}>Anders, nl:</option>`;
    const vrijeTekstZichtbaar = !matchGevonden && geselecteerdeWaarde;
    return `<select id="${selectId}" class="veld-input" style="width:100%;margin-bottom:3px;"
        onchange="_gebruikDropdownGewijzigd('${tekstId}', this.value, '${naamGroep}')">${opties}</select>
      <input type="text" id="${tekstId}" class="veld-input" style="width:100%;display:${vrijeTekstZichtbaar ? 'block' : 'none'};"
        value="${vrijeTekstZichtbaar ? geselecteerdeWaarde.replace(/"/g,'&quot;') : ''}" placeholder="Eigen omschrijving..."
        oninput="_vergRechtsGewijzigd('o-gebruiksaanwijzing', this.value, '${naamGroep}')">`;
  }

  // --- Diakritische tekens normaliseren (fenytoine <-> fenytoïne) en de
  // dichtstbijzijnde optie uit het gecontroleerde assortiment vinden. Globaal
  // (niet lokaal binnen bouwVergelijkingsTabel), zodat _kiesVergRadio dit ook
  // kan gebruiken bij het terugklikken naar de databasezijde. ---
  const _ontleedAccent = (s) => (s || '').toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '');
  const _formatteerPostcode = (postcode) => (postcode || '').replace(/\s+/g, '').toUpperCase();

  const _woordenVoorMatch = (s) => {
    let genorm = _ontleedAccent(s);
    // Apotheek-conventie: 'Xmg/g' betekent X/10 procent (200mg/g = 20%) —
    // zonder deze omzetting gaat de concentratie-informatie verloren en
    // zouden 5%/10%/20%-varianten van hetzelfde medicijn niet te onderscheiden zijn.
    genorm = genorm.replace(/(\d+)\s*mg\s*\/\s*g\b/g, (_, x) => `${parseInt(x, 10) / 10}%`);
    return genorm.split(/[^a-z0-9]+/).filter(w => w.length >= 3 || /^\d+$/.test(w));
  };

  // --- Generieke woord-overlap-matching tegen een willekeurige lijst met
  // kandidaat-namen (strings). Gebruikt door zowel het medicijn-dropdown
  // (tegen MEDICIJN_OPTIES) als de permutatiezoekopdracht (tegen de
  // opgehaalde database-namen) — één beproefde matchlogica, niet dupliceren. ---
  const _besteNaamMatch = (tekst, kandidaatNamen) => {
    if (!tekst) return '';
    const woordenTekst = _woordenVoorMatch(tekst);
    if (woordenTekst.length === 0) return '';
    const eersteWoordTekst = woordenTekst[0];

    let besteScore = 0, besteWaarde = '';
    for (const waarde of kandidaatNamen) {
      if (!waarde) continue;
      const woordenOptie = _woordenVoorMatch(waarde);
      if (woordenOptie.length === 0) continue;
      const eersteWoordOptie = woordenOptie[0];
      // Het eerste woord (bij Nederlandse apotheeknamen bijna altijd de
      // werkzame stof) moet overeenkomen — voorkomt dat 'Fenytoïne' matcht
      // met 'Baclofen / Fenytoïne' enkel omdat dat woord daar ook in voorkomt.
      if (eersteWoordTekst !== eersteWoordOptie
          && !eersteWoordTekst.startsWith(eersteWoordOptie) && !eersteWoordOptie.startsWith(eersteWoordTekst)) {
        continue;
      }
      const setTekst = new Set(woordenTekst), setOptie = new Set(woordenOptie);
      let overlap = 0;
      for (const w of setTekst) if (setOptie.has(w)) overlap++;
      const kleinsteSize = Math.min(setTekst.size, setOptie.size);
      const score = kleinsteSize > 0 ? overlap / kleinsteSize : 0;
      if (score > besteScore) { besteScore = score; besteWaarde = waarde; }
    }
    return besteScore >= 0.34 ? besteWaarde : '';
  };

  const _matchMedicijnOptie = (tekst) => _besteNaamMatch(tekst, MEDICIJN_OPTIES.map(([waarde]) => waarde));

  function _bsnElfproef(waarde) {
    if (waarde.length !== 9) return false;
    const cijfers = waarde.split('').map(Number);
    if (cijfers.every(c => c === 0)) return false; // 000000000 is nooit geldig
    let som = 0;
    for (let i = 0; i < 8; i++) som += (9 - i) * cijfers[i];
    som += -1 * cijfers[8];
    return som % 11 === 0;
  }

  function valideerBSNEmail(input) {
    // Verwijder alles behalve cijfers
    const waarde = input.value.replace(/[^0-9]/g, '');
    if (input.value !== waarde) input.value = waarde;
    const geldig = waarde.length === 9 && _bsnElfproef(waarde);
    input.style.borderColor = waarde.length === 0 ? '' : (geldig ? 'var(--success)' : 'var(--danger)');
    input.style.background = waarde.length === 0 ? '' : (geldig ? '#f0fff4' : '#fff5f5');
    const fout = document.getElementById('bsn-email-fout');
    if (fout) {
      fout.style.display = (!geldig && waarde.length > 0) ? 'block' : 'none';
      if (waarde.length === 9 && !geldig) fout.textContent = '⚠ Dit BSN voldoet niet aan de elfproef — controleer het nummer';
      else fout.textContent = '⚠ BSN moet exact 9 cijfers zijn (geen spaties of letters)';
    }
  }

  // --- Toont de ruwe uitgelezen recept-data (interim weergave terwijl de
  // kandidatenzoekopdracht nog loopt) ---
  function toonUitgelezenData(recept) {
    const velden = [
      ['Patiënt', recept.patient_naam],
      ['Geboortedatum', recept.geboortedatum],
      ['BSN', recept.bsn],
      ['Adres', recept.straat ? recept.straat + ', ' + recept.postcode_plaats : recept.postcode_plaats],
      ['Medicijn', recept.medicijn],
      ['Hoeveelheid', recept.hoeveelheid],
      ['Herhaalrecept', recept.iter],
      ['Gebruiksaanwijzing', recept.gebruiksaanwijzing],
      ['Voorschrijver', recept.voorschrijver],
      ['AGB-code', recept.agb_code],
      ['BIG-nummer', recept.big_nummer],
      ['Receptdatum', recept.recept_datum],
    ];

    const geldigBadge = recept.geldig !== false
      ? '<span class="badge badge-ok" style="margin-bottom:10px;display:inline-block">✓ Recept geldig</span>'
      : '<span class="badge" style="background:#fdecea;color:var(--danger);margin-bottom:10px;display:inline-block">⛔ Recept mogelijk verlopen</span>';

    let html = geldigBadge;
    html += `<div style="font-size:11px;color:var(--muted);margin-bottom:8px;">Vertrouwen: ${recept.vertrouwen || '—'}%</div>`;

    velden.forEach(([l, v]) => {
      if (v && v !== 'null') {
        html += `<div style="display:grid;grid-template-columns:130px 1fr;gap:6px;margin-bottom:5px;font-size:12px;">
          <span style="color:var(--muted)">${l}</span>
          <span style="font-weight:500">${v}</span>
        </div>`;
      }
    });

    document.getElementById('uitgelezenInhoud').innerHTML = html;
  }

  // Helper: vul een enkel veld in als het nog leeg is
  function prefillVeld(veldnaam, waarde) {
    const mapping = {
      'bsn': 'o-bsn', 'geboortedatum': 'o-geboortedatum', 'email': 'o-email',
      'telefoon': 'o-telefoon', 'straat': 'o-straat', 'voornaam': 'o-voornaam',
      'achternaam': 'o-achternaam',
    };
    const id = mapping[veldnaam];
    if (!id) return;
    const el = document.getElementById(id);
    if (el && !el.value && waarde) el.value = waarde;
  }

  // --- Velden invullen vanuit recept ---
  function prefillOrderVelden(recept) {
    const naam = recept.patient_naam || '';
    const delen = naam.split(' ');
    const veld = id => document.getElementById(id);
    if (veld('o-voornaam')) veld('o-voornaam').value = delen[0] || '';
    if (veld('o-achternaam')) veld('o-achternaam').value = delen.slice(1).join(' ') || '';
    if (veld('o-geboortedatum')) veld('o-geboortedatum').value = recept.geboortedatum || '';
    if (veld('o-email')) veld('o-email').value = recept.email || '';
    if (veld('o-telefoon')) veld('o-telefoon').value = recept.telefoon || '';
    if (veld('o-straat')) veld('o-straat').value = recept.straat || '';
    if (veld('o-postcode_plaats')) veld('o-postcode_plaats').value = recept.postcode_plaats || '';
    // Medicijn: voorlopige invulling met de ruwe recept-tekst — dit IS de
    // definitieve waarde (geen fuzzy-matching meer), de vergelijkingstabel
    // toont 'm straks letterlijk zodra het dossier laadt.
    if (veld('o-medicijn')) veld('o-medicijn').value = recept.medicijn || '';
    if (veld('o-hoeveelheid')) veld('o-hoeveelheid').value = recept.hoeveelheid || '';
    if (veld('o-gebruiksaanwijzing')) veld('o-gebruiksaanwijzing').value = recept.gebruiksaanwijzing || '';
    if (veld('o-voorschrijver')) veld('o-voorschrijver').value = recept.voorschrijver || '';
    if (veld('o-agb_code')) veld('o-agb_code').value = recept.agb_code || '';

    // E-mailadres logica:
    // - Farmamed/apotheekwoerden domeinen zijn nooit van de patient
    // - Alleen afzender-email gebruiken als die veel lijkt op recept-email
    // - Anders: recept-email gebruiken als suggestie
    // 'huidigeEmail' bestaat alleen in de e-mailstroom (emails.html) — daarbuiten
    // (bijv. Balie) valt dit blok stil weg en blijft de basis-invulling hierboven staan.
    const _actieveEmail = (typeof huidigeEmail !== 'undefined') ? huidigeEmail : null;
    if (veld('o-email') && _actieveEmail) {
      const receptEmail = (recept.email || '').toLowerCase().trim();
      const afzenderEmail = (_actieveEmail.afzender || '').toLowerCase().trim();

      // Interne domeinen die nooit van een patient zijn
      const interneDomeinen = ['farmamed.nl', 'apotheekwoerden.nl'];
      const afzenderIsIntern = interneDomeinen.some(d => afzenderEmail.endsWith('@' + d));

      // Verwijder oude hint
      const oudeHint = document.getElementById('email-hint');
      if (oudeHint) oudeHint.remove();

      let gebruiktEmail = receptEmail; // standaard: recept-email
      let hint = null;

      if (!afzenderIsIntern && receptEmail) {
        // Bereken gelijkenis tussen afzender en recept-email
        // Eenvoudige gelijkenis: deel voor @ vergelijken
        const afzenderUser = afzenderEmail.split('@')[0];
        const receptUser = receptEmail.split('@')[0];
        const gemeenschappelijk = [...afzenderUser].filter(c => receptUser.includes(c)).length;
        const gelijkenis = gemeenschappelijk / Math.max(afzenderUser.length, receptUser.length);

        if (gelijkenis >= 0.6) {
          // Grote gelijkenis - afzender is waarschijnlijk de patient
          gebruiktEmail = afzenderEmail;
          hint = '📧 E-mail uit mail gebruikt (lijkt op recept-email)';
        }
      } else if (!afzenderIsIntern && !receptEmail) {
        // Geen recept-email, afzender is niet intern - gebruik afzender
        gebruiktEmail = afzenderEmail;
      }

      veld('o-email').value = gebruiktEmail;

      if (hint) {
        const hintEl = document.createElement('div');
        hintEl.style.cssText = 'font-size:11px;color:var(--teal-dk);padding-left:130px;margin-top:-4px;margin-bottom:4px;';
        hintEl.textContent = hint;
        hintEl.id = 'email-hint';
        const emailRij = veld('o-email').closest('.veld-rij');
        if (emailRij) emailRij.insertAdjacentElement('afterend', hintEl);
      }
    }
    if (veld('o-bsn')) {
      veld('o-bsn').value = recept.bsn || '';
      const bsnWaarde = recept.bsn || '';
      if (bsnWaarde.length === 9 && /^\d{9}$/.test(bsnWaarde)) {
        // Geldig BSN - groen
        veld('o-bsn').style.borderColor = 'var(--success)';
        veld('o-bsn').style.background = '#f0fff4';
        const fout = document.getElementById('bsn-email-fout');
        if (fout) fout.style.display = 'none';
      } else if (recept.bsn_fout && bsnWaarde === '') {
        // BSN uitgelezen maar niet geldig - rood leeg veld
        veld('o-bsn').style.borderColor = 'var(--danger)';
        veld('o-bsn').style.background = '#fff5f5';
        const fout = document.getElementById('bsn-email-fout');
        if (fout) { fout.style.display = 'block'; fout.textContent = '⚠ BSN niet goed uitgelezen — voer handmatig in'; }
      }
    }
  }

  // --- Extra receptregels: meerdere medicijnen in één order (e-mail- en Balie-stroom) ---
  // De eerste regel blijft de vergelijkingstabel (o-medicijn, o-hoeveelheid, o-iter, o-gebruiksaanwijzing).
  // Hier komen de EXTRA regels bij. Alleen zichtbaar als de pagina window._extraRegelsToegestaan = true zet.
  window._extraRegels = window._extraRegels || [];
  function _xrEsc(s) { return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;'); }
  function extraRegelsInhoud() {
    const regels = window._extraRegels;
    const rijen = regels.map((r, i) => `
      <div style="display:grid;grid-template-columns:1.6fr 1fr 0.7fr 1.6fr auto;gap:6px;align-items:center;margin-bottom:6px;">
        ${_bouwMedicijnSelectHtml('xr-med-' + i, r.medicijn || '', `extraRegelZet(${i},'medicijn',this.value)`)}
        <input class="veld-input" placeholder="hoeveelheid, bijv. 60 gram" value="${_xrEsc(r.hoeveelheid)}" onchange="extraRegelZet(${i},'hoeveelheid',this.value)">
        <input class="veld-input" placeholder="iter" value="${_xrEsc(r.iter)}" onchange="extraRegelZet(${i},'iter',this.value)">
        <input class="veld-input" placeholder="gebruiksaanwijzing" value="${_xrEsc(r.gebruiksaanwijzing)}" onchange="extraRegelZet(${i},'gebruiksaanwijzing',this.value)">
        <button class="btn" style="padding:2px 8px;" title="Regel weghalen" onclick="extraRegelWeg(${i})">✕</button>
      </div>`).join('');
    return `<div style="border-top:1px solid var(--border);padding-top:8px;">
      <div style="font-size:11px;color:var(--muted);margin-bottom:6px;">${regels.length ? 'Extra receptregels in deze order (medicijn · hoeveelheid · iter · gebruiksaanwijzing):' : 'Staan er meer medicijnen op het recept? Voeg ze toe aan dezelfde order.'}</div>
      ${rijen}
      <button class="btn" style="font-size:12px;padding:4px 10px;" onclick="extraRegelToevoegen()">＋ Extra medicijn (receptregel)</button>
    </div>`;
  }
  function extraRegelsPaneelHtml() {
    if (!window._extraRegelsToegestaan) return '';
    return `<div id="extraRegelsPaneel" style="margin-top:10px;">${extraRegelsInhoud()}</div>`;
  }
  function extraRegelsTeken() {
    const el = document.getElementById('extraRegelsPaneel');
    if (el) el.innerHTML = extraRegelsInhoud();
  }
  function extraRegelsReset() { window._extraRegels = []; extraRegelsTeken(); }
  function extraRegelToevoegen() {
    window._extraRegels.push({ medicijn: '', hoeveelheid: '', iter: (document.getElementById('o-iter')?.value || ''), gebruiksaanwijzing: '' });
    extraRegelsTeken();
  }
  function extraRegelZet(i, veld, waarde) { if (window._extraRegels[i]) window._extraRegels[i][veld] = waarde; }
  function extraRegelWeg(i) { window._extraRegels.splice(i, 1); extraRegelsTeken(); }
  // Alle regels (eerste uit de tabel + extra's met een medicijn), in de vorm die /api/maak-order verwacht
  function alleOrderRegels() {
    const veld = id => document.getElementById(id)?.value || '';
    const eerste = { medicijn: veld('o-medicijn'), hoeveelheid: veld('o-hoeveelheid'), iter: veld('o-iter'), gebruiksaanwijzing: veld('o-gebruiksaanwijzing') };
    const extra = (window._extraRegels || []).filter(r => (r.medicijn || '').trim())
      .map(r => ({ medicijn: r.medicijn, hoeveelheid: r.hoeveelheid, iter: r.iter, gebruiksaanwijzing: r.gebruiksaanwijzing }));
    return [eerste, ...extra];
  }

  // --- Order aanmaken ---
  // --- Bouwt de order-payload op uit de zichtbare velden — gedeeld door de
  // preview-stap en de daadwerkelijke aanmaak, zodat ze gegarandeerd exact
  // dezelfde gegevens gebruiken. ---
  // 'overrides' laat een aanroepende pagina bron/email-velden aanpassen
  // (bijv. Balie: _bouwOrderPayload({ bron: 'balie' })) zonder dat 'email'
  // hier hard het standaardgeval blijft voor iedere stroom.
  function _bouwOrderPayload(overrides) {
    overrides = overrides || {};
    const veld = id => document.getElementById(id)?.value || '';
    const voornaam = veld('o-voornaam');
    const achternaam = veld('o-achternaam');
    const _actieveEmail = (typeof huidigeEmail !== 'undefined') ? huidigeEmail : null;
    const _heeftExtra = (window._extraRegels || []).some(r => (r.medicijn || '').trim());
    return {
      ...(_heeftExtra ? { regels: alleOrderRegels() } : {}),
      patient_naam: `${voornaam} ${achternaam}`.trim(),
      geboortedatum: veld('o-geboortedatum'),
      bsn: veld('o-bsn'),
      email: veld('o-email'),
      telefoon: veld('o-telefoon'),
      straat: veld('o-straat'),
      postcode_plaats: veld('o-postcode_plaats'),
      medicijn: veld('o-medicijn'),
      hoeveelheid: veld('o-hoeveelheid'),
      iter: veld('o-iter'),
      gebruiksaanwijzing: veld('o-gebruiksaanwijzing'),
      voorschrijver: veld('o-voorschrijver'),
      agb_code: veld('o-agb_code'),
      bron: 'email',
      email_uid: _actieveEmail?.uid || '',
      email_onderwerp: _actieveEmail?.onderwerp || '',
      ...overrides,
    };
  }

  // --- Entry point van de 'Order aanmaken'-knop: toont EERST een preview
  // (exact dezelfde berekening als de server straks echt gebruikt), en
  // vraagt om bevestiging vóórdat er daadwerkelijk iets wordt aangemaakt. ---
  async function maakOrder(overrides) {
    const btn = document.getElementById('btnMaakOrder');
    const status = document.getElementById('statusTekst');
    btn.disabled = true;
    btn.textContent = '⏳ Voorbeeld ophalen…';

    const payload = _bouwOrderPayload(overrides);
    window._pendingOrderPayload = payload;

    try {
      const res = await fetch('/api/preview-order', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload)
      });
      const preview = await res.json();
      if (preview.fout) throw new Error(preview.fout);
      toonOrderPreview(preview);
      btn.disabled = false;
      btn.textContent = '📊 Order Samenvatten';
    } catch(e) {
      document.getElementById('orderMelding').innerHTML = `<div class="melding melding-fout">✕ Kon geen voorbeeld ophalen: ${e.message}</div>`;
      btn.disabled = false;
      btn.textContent = '📊 Order Samenvatten';
    }
  }

  // --- Toont de preview als bevestigingsscherm, met een expliciete
  // 'Bevestig en maak order aan'-knop vóór er daadwerkelijk iets gebeurt. ---
  function toonOrderPreview(preview) {
    const regelsHtml = preview.regels.map(r =>
      `<div style="display:flex;justify-content:space-between;padding:3px 0;">
        <span>${r.aantal}× ${r.naam}</span>
        <span style="font-family:monospace;">€${r.bedrag.toFixed(2)}</span>
      </div>`
    ).join('');

    const waarschuwing = !preview.medicijn_gevonden
      ? `<div class="melding melding-fout" style="margin-bottom:8px;">⚠ Medicijn "${preview.medicijn}" niet gevonden in WooCommerce — deze regel wordt NIET meegenomen in de order. Controleer de medicijnkeuze voordat je doorgaat.</div>`
      : '';

    document.getElementById('orderMelding').innerHTML = `
      <div style="border:1px solid var(--border);border-radius:10px;padding:14px;background:white;margin-top:8px;">
        <div style="font-weight:600;font-size:13px;margin-bottom:8px;">Controleer voordat je de order aanmaakt:</div>
        ${waarschuwing}
        <div style="font-size:12px;color:var(--muted);margin-bottom:6px;">${preview.patient_naam || '—'} · ${preview.email || '—'}</div>
        <div style="font-size:12px;border-top:1px solid var(--border);padding-top:6px;">${regelsHtml}</div>
        ${preview.coulance_van_toepassing ? `<div style="font-size:11px;color:var(--teal-dk);margin-top:4px;">ℹ Coulance-korting van toepassing (€${preview.coulance_bedrag_per_tube.toFixed(2)} per tube)</div>` : ''}
        <div style="display:flex;justify-content:space-between;font-weight:600;font-size:13px;border-top:1px solid var(--border);margin-top:6px;padding-top:6px;">
          <span>Totaal</span><span style="font-family:monospace;">€${preview.totaal.toFixed(2)}</span>
        </div>
        <div style="margin-top:12px;display:flex;gap:8px;">
          <button onclick="bevestigOrderAanmaak()" style="flex:1;padding:9px;background:var(--success);color:white;border:none;border-radius:6px;cursor:pointer;font-size:12px;font-family:'DM Sans',sans-serif;">✓ Bevestig en maak order aan</button>
          <button onclick="document.getElementById('orderMelding').innerHTML=''" style="padding:9px 14px;background:white;color:var(--muted);border:1px solid var(--border);border-radius:6px;cursor:pointer;font-size:12px;font-family:'DM Sans',sans-serif;">Annuleren</button>
        </div>
      </div>`;
  }

  // --- Bouwt de HTML voor een keuzelijst van kandidaten (puur, zet niks zelf) ---
  // --- Toont het nieuwe-patiënt-scherm (lege linkerkant, rechterkant gevuld
  // vanuit de OCR-data, volledig bewerkbaar) — herbruikbaar vanuit zowel het
  // 0-kandidaten-pad als 'geen van deze kandidaten klopt' in de lijst. ---
  function toonNieuwePatientTabel(lijstFnNaam) {
    const vers = window._zoekEmailAnalyse || {};
    window._huidigDossierNaam = 'Nieuwe patiënt';
    window._huidigDossierPatientId = null;
    const html = bouwVergelijkingsTabel({}, vers, null, null, lijstFnNaam, null);
    document.getElementById('uitgelezenInhoud').innerHTML =
      `<div class="melding melding-warn">⚠ Nieuwe patiënt — geen eerdere bestelling gevonden. Vul de gegevens hieronder aan waar nodig.</div>` + html;
    const btn = document.getElementById('btnMaakOrder');
    if (btn) btn.disabled = false;
  }

  function bouwKandidatenLijstHtml(kandidaten, kiesFn) {
    const badge = k => k.match_methode === 'bsn' ? '🔐 BSN' :
                        (k.match_methode === 'email' || k.match_methode === 'email_wc' || k.match_methode === 'woocommerce') ? '✉ Email' :
                        k.match_methode === 'telefoon' ? '☎ Telefoon' :
                        `~ Naam (${k.match_score}%)`;
    const lijstFnNaam = kiesFn === 'kiesKandidaatBijlage' ? 'toonKandidatenLijstBijlage' : 'toonKandidatenLijst';
    return `
      <div style="font-size:12px;font-weight:600;margin-bottom:8px;">
        ${kandidaten.length} mogelijke patiënten gevonden — kies de juiste:
      </div>
      <div style="display:flex;flex-direction:column;gap:6px;">
        ${kandidaten.map((k, i) => `
          <div onclick='${kiesFn}(${k.id ?? 'null'}, ${JSON.stringify(k).replace(/'/g, "&apos;")})'
            style="padding:8px 10px;border:1px solid var(--border);border-radius:8px;cursor:pointer;font-size:12px;"
            onmouseover="this.style.background='var(--teal-lt)'" onmouseout="this.style.background='white'">
            <div style="display:flex;justify-content:space-between;align-items:center;">
              <span style="font-weight:600;">${k.voornaam || ''} ${k.achternaam || ''}</span>
              <span style="display:flex;gap:4px;">
                ${k.medicijn_match ? '<span style="padding:2px 6px;background:#fef9e7;color:var(--warn);border-radius:5px;font-size:10px;">💊 medicijn komt overeen</span>' : ''}
                <span style="padding:2px 6px;background:#eafaf1;color:var(--success);border-radius:5px;font-size:10px;">${badge(k)}</span>
              </span>
            </div>
            <div style="color:var(--muted);margin-top:2px;">${k.email || '—'} ${k.telefoon ? '· ' + k.telefoon : ''} ${k.plaats ? '· ' + k.plaats : ''}</div>
          </div>
        `).join('')}
        <div onclick="toonNieuwePatientTabel('${lijstFnNaam}')"
          style="padding:8px 10px;border:1px dashed var(--border);border-radius:8px;cursor:pointer;font-size:12px;color:var(--muted);text-align:center;"
          onmouseover="this.style.background='var(--teal-lt)';this.style.color='var(--teal-dk)'" onmouseout="this.style.background='white';this.style.color='var(--muted)'">
          Geen van deze — nieuwe patiënt aanmaken
        </div>
      </div>`;
  }

  // 'wcLaatsteOrder' (optioneel): een uit WooCommerce gevonden eerdere order, in dezelfde vorm als een
  // dossier-order ({wc_order_id, wc_datum, medicijn, gebruiksaanwijzing, hoeveelheid, iter, ...}). Hiermee
  // krijgt ook een patiënt zonder lokaal dossier de vergelijkingstabel mét de vorige order.
  async function haalDossierHtml(patientId, kandidaat, medicijnHint, lijstFnNaam, wcLaatsteOrder) {
    lijstFnNaam = lijstFnNaam || 'toonKandidatenLijst';
    const vertrouwen = kandidaat?.match_score != null ? Math.round(kandidaat.match_score) : null;

    // WooCommerce-only kandidaat (nog geen lokale patiënt-id) — geen orderhistorie beschikbaar
    if (!patientId) {
      const versWc = window._zoekEmailAnalyse || {};
      window._huidigDossierNaam = `${kandidaat.voornaam || ''} ${kandidaat.achternaam || ''}`.trim();
      window._huidigDossierPatientId = null;
      const html = bouwVergelijkingsTabel(kandidaat, { ...versWc, medicijn: medicijnHint || versWc.medicijn || '' }, wcLaatsteOrder || null, wcLaatsteOrder ? 1 : null, lijstFnNaam, vertrouwen)
        + (wcLaatsteOrder
          ? `<div style="font-size:11px;margin-top:6px;color:var(--warn);">⚠ Patiënt gevonden via een eerdere WooCommerce-order, nog geen lokaal patiëntdossier.</div>`
          : `<div style="font-size:11px;margin-top:6px;color:var(--warn);">⚠ Gevonden via WooCommerce, nog geen lokaal patiëntdossier — geen orderhistorie beschikbaar.</div>`);
      const btnWc = document.getElementById('btnMaakOrder');
      if (btnWc) btnWc.disabled = false;
      return { ok: true, patient: kandidaat, orders: [], html };
    }

    let p = null;
    try {
      const resp = await fetch(`/api/patient/${patientId}`);
      p = await resp.json();
    } catch(e) {
      return { ok: false, html: `<div class="melding melding-warn">⚠ Kon dossier niet laden: ${e.message}</div>` };
    }
    if (p.fout) {
      return { ok: false, html: `<div class="melding melding-warn">⚠ ${p.fout}</div>` };
    }

    // In de Orders-stroom is de order die nu wordt behandeld zelf ook al in het dossier opgeslagen:
    // "laatste order" moet dan de VORIGE zijn. Zonder eerdere order: melding 'nieuwe order'.
    // (window._huidigeOrderId wordt alleen door orders.html gezet; Balie/E-mail blijven ongewijzigd.)
    const uitTeSluiten = window._huidigeOrderId ? String(window._huidigeOrderId) : '';
    const orders = (p.orders || []).filter(o => !uitTeSluiten || String(o.wc_order_id) !== uitTeSluiten);
    const vers = window._zoekEmailAnalyse || {};
    const laatsteOrder = orders[0];

    window._huidigDossierNaam = `${p.voornaam || ''} ${p.achternaam || ''}`.trim();
    window._huidigDossierPatientId = p.id;

    const html = bouwVergelijkingsTabel(p, vers, laatsteOrder, orders.length, lijstFnNaam, vertrouwen);
    const btnBestaand = document.getElementById('btnMaakOrder');
    if (btnBestaand) btnBestaand.disabled = false;
    return { ok: true, patient: p, orders, html };
  }

  // --- Bouwt de volledige vergelijk-en-pas-aan-tabel, exact volgens het
  // opgeleverde ontwerp: kolomkoppen ÉÉN keer bovenaan (niet per rij), radio-
  // rondjes, R/S/D-receptnotatie, en de KEUZE-rij (klonen vs. aanpassen). ---
  function bouwVergelijkingsTabel(p, vers, laatsteOrder, aantalOrders, lijstFnNaam, vertrouwen) {
    const zet = (id, waarde) => { const el = document.getElementById(id); if (el) el.value = waarde || ''; };
    // Zet een waarde om in een JS-stringliteral die VEILIG in een
    // onclick="..."-attribuut past. De oude versie gebruikte JSON.stringify()
    // (altijd DUBBELE aanhalingstekens) — die botsten met de dubbele
    // aanhalingstekens van het omliggende onclick="..."-attribuut zodra de
    // waarde iets bevatte (bijv. een medicijnnaam), waardoor de browser het
    // attribuut vroegtijdig afkapte en de onclick-handler kapotte, niet meer
    // uitvoerbare JavaScript werd — de knop deed dan niets meer. Nu: een
    // ENKEL aangehaalde JS-string (consistent met de andere argumenten
    // hieronder), met backslash/quote/newline JS-geëscaped én eventuele " en
    // & HTML-geëscaped, zodat het nooit meer het omliggende attribuut kan
    // afsluiten, ongeacht wat de waarde bevat.
    const escAttr = (s) => {
      let t = String(s || '')
        .replace(/\\/g, '\\\\')
        .replace(/'/g, "\\'")
        .replace(/\n/g, '\\n')
        .replace(/\r/g, '');
      t = t.replace(/&/g, '&amp;').replace(/"/g, '&quot;');
      return `'${t}'`;
    };

    // --- Rijen met radiorondjes (links = database, "wat het is"; rechts =
    // e-mail/recept, bewerkbaar). Standaard wint database als die iets heeft. ---
    const geenBestaandeNaam = !p.voornaam && !p.achternaam;
    const radioRijen = [
      { label: 'Naam', veldId: null, split: true, naamBewerkbaar: geenBestaandeNaam,
        dbWaarde: `${p.voornaam || ''} ${p.achternaam || ''}`.trim(), versWaarde: vers.naam || '' },
      { label: 'Geboortedatum', veldId: 'o-geboortedatum', dbWaarde: p.geboortedatum, versWaarde: vers.geboortedatum },
      { label: 'BSN', veldId: 'o-bsn', dbWaarde: p.bsn, versWaarde: vers.bsn },
      { label: 'Telefoon', veldId: 'o-telefoon', dbWaarde: p.telefoon, versWaarde: vers.telefoon },
      { label: 'Email', veldId: 'o-email', dbWaarde: p.email, versWaarde: vers.email },
      { label: 'Adres', veldId: 'o-straat', dbWaarde: p.adres, versWaarde: vers.straat },
      { label: 'Postcode/Woonplaats', veldId: 'o-postcode_plaats',
        dbWaarde: p.plaats ? `${_formatteerPostcode(p.postcode)} ${p.plaats}`.trim() : '',
        versWaarde: vers.woonplaats ? `${_formatteerPostcode(vers.postcode)} ${vers.woonplaats}`.trim() : '' },
    ];
    // Voorschrijver/AGB-code: hier wint standaard de RECHTERKANT (recept/AIS),
    // want dat is doorgaans actueler dan wat er op de laatste order stond.
    const radioRijenVoorschrijver = [
      { label: 'Voorschrijver', veldId: 'o-voorschrijver', dbWaarde: p.voorschrijver_naam, versWaarde: vers.voorschrijver, standaardRechts: true },
      { label: 'AGB-code', veldId: 'o-agb_code', dbWaarde: p.voorschrijver_agb_code, versWaarde: vers.agb_code, standaardRechts: true },
    ];

    let radioTeller = 0;
    const bouwRadioRij = (rij) => {
      radioTeller++;
      const naamGroep = `verg_${radioTeller}`;
      const standaardRechts = !!rij.standaardRechts && !!rij.versWaarde;
      const linksActief = rij.dbWaarde && !standaardRechts;
      const rechtsActief = !linksActief;

      // Startwaarde in het echte (bewerkbare) veld
      const startWaarde = linksActief ? rij.dbWaarde : (rij.versWaarde || rij.dbWaarde || '');
      if (rij.split) {
        const delen = startWaarde.split(' ');
        zet('o-voornaam', delen[0] || ''); zet('o-achternaam', delen.slice(1).join(' ') || '');
      } else if (rij.veldId) {
        zet(rij.veldId, startWaarde);
      }

      const linksHtml = rij.dbWaarde
        ? `<span class="verg-waarde-db">${rij.dbWaarde}</span>`
        : `<span class="verg-ontbreekt">—</span>`;

      let rechtsHtml;
      if (rij.split && rij.naamBewerkbaar) {
        // Nieuwe patiënt: geen bestaande naam om op te vertrouwen — direct
        // invulbaar maken, in plaats van het onveranderlijke streepje dat
        // hoort bij 'naam komt uit patiëntherkenning'.
        const delenVoor = (startWaarde || '').split(' ');
        const voorIn = delenVoor[0] || '';
        const achterIn = delenVoor.slice(1).join(' ') || '';
        rechtsHtml = `<span style="display:flex;gap:4px;">
          <input type="text" id="verg-o-voornaam" placeholder="Voornaam" value="${voorIn.replace(/"/g,'&quot;')}" style="width:50%;"
            oninput="_vergNaamGewijzigd('${naamGroep}')">
          <input type="text" id="verg-o-achternaam" placeholder="Achternaam" value="${achterIn.replace(/"/g,'&quot;')}" style="width:50%;"
            oninput="_vergNaamGewijzigd('${naamGroep}')"></span>`;
      } else if (rij.split) {
        // Bestaande patiënt: naam komt uit patiëntherkenning en is hier niet
        // apart bewerkbaar, maar de uitgelezen recept-naam wél tonen (i.p.v.
        // altijd een streepje) zodat de balie-medewerker kan controleren of
        // het uitgelezen recept bij deze patiënt past.
        rechtsHtml = rij.versWaarde
          ? `<span class="verg-waarde-recept" style="display:inline-block;padding:3px 6px;">${rij.versWaarde}</span>`
          : `—`;
      } else if (rij.isMedicijnSelect) {
        // LETTERLIJK rij.versWaarde (het uitgelezen recept), NOOIT startWaarde
        // — startWaarde is de DATABASE-waarde zodra er een laatste order
        // bestaat (linksActief), en die hoort hier niet te verschijnen: de
        // rechterkant mag alleen tonen wat er daadwerkelijk is uitgelezen, of
        // niets als dat niet lukte. (linksHtml hierboven gebruikt om diezelfde
        // reden ook altijd letterlijk rij.dbWaarde, nooit startWaarde.)
        rechtsHtml = _bouwMedicijnSelectHtml(`verg-${rij.veldId}`, rij.versWaarde || '', `_vergRechtsGewijzigd('${rij.veldId}', this.value, '${naamGroep}'); _medicijnGewijzigd(this.value);`);
      } else if (rij.isHoeveelheidSelect && rij.permutaties && rij.permutaties.hoeveelheden.length > 0) {
        rechtsHtml = _bouwHoeveelheidSelectHtml(`verg-${rij.veldId}`, rij.versWaarde || '', rij.permutaties, `_vergRechtsGewijzigd('${rij.veldId}', this.value, '${naamGroep}')`);
      } else if (rij.isGebruikSelect && rij.permutaties && rij.permutaties.gebruik_opties.length > 0) {
        rechtsHtml = _bouwGebruikSelectHtml(`verg-${rij.veldId}-select`, `verg-${rij.veldId}`, rij.versWaarde || '', rij.permutaties, naamGroep);
      } else if (rij.isTextarea) {
        rechtsHtml = `<span class="verg-waarde-recept"><textarea id="verg-${rij.veldId}" rows="2"
          oninput="_vergRechtsGewijzigd('${rij.veldId}', this.value, '${naamGroep}')">${(rij.versWaarde || (rechtsActief ? startWaarde : ''))}</textarea></span>`;
      } else {
        rechtsHtml = `<span class="verg-waarde-recept"><input type="text" id="verg-${rij.veldId}" value="${(rij.versWaarde || (rechtsActief ? startWaarde : '')).replace(/"/g,'&quot;')}"
          oninput="_vergRechtsGewijzigd('${rij.veldId}', this.value, '${naamGroep}')"></span>`;
      }

      const rechtsTdId = (rij.isHoeveelheidSelect || rij.isGebruikSelect || rij.isMedicijnSelect) ? ` id="cel-${rij.veldId}"` : '';
      if (rij.veldId === 'o-hoeveelheid') window._hoeveelheidNaamGroep = naamGroep;
      if (rij.veldId === 'o-gebruiksaanwijzing') window._gebruikNaamGroep = naamGroep;
      const selectSoort = rij.isMedicijnSelect ? 'medicijn' : (rij.isHoeveelheidSelect ? 'hoeveelheid' : (rij.isGebruikSelect ? 'gebruik' : ''));
      return `<tr>
        <td class="verg-label">${rij.prefix ? `<span class="recept-prefix">${rij.prefix}</span> ` : ''}${rij.label}</td>
        <td class="verg-radio"><span onclick="_kiesVergRadio(this,'links','${naamGroep}','${rij.veldId || ''}', ${escAttr(rij.dbWaarde)}, ${!!rij.split}, '${selectSoort}')" style="cursor:pointer;">${linksActief ? '●' : '○'}</span></td>
        <td>${linksHtml}</td>
        <td class="verg-radio" id="radio-rechts-${naamGroep}"><span onclick="_kiesVergRadio(this,'rechts','${naamGroep}','${rij.veldId || ''}', ${escAttr(rij.versWaarde)}, ${!!rij.split}, '${selectSoort}')" style="cursor:pointer;">${rechtsActief ? '●' : '○'}</span></td>
        <td${rechtsTdId}>${rechtsHtml}</td>
      </tr>`;
    };

    const radioRijenHtml = radioRijen.map(bouwRadioRij).join('')
      + `<tr><td colspan="5" style="border-bottom:none;padding:2px;"></td></tr>`
      + radioRijenVoorschrijver.map(bouwRadioRij).join('');

    // --- Herhalen/jaarrecept-detectie: als deze termen ergens in de recept-
    // gegevens voorkomen, stellen we een geldigheidsdatum 364 dagen vanaf
    // vandaag voor, en laten we de rechterkant (recept) standaard winnen —
    // dat is dan een concrete, betekenisvolle instructie op het recept die
    // niet zomaar door een lege/onbekende laatste-order-waarde overstemd
    // moet worden.
    const _bepaalHerhaalInfo = (v) => {
      const tekst = `${v.iter || ''} ${v.gebruiksaanwijzing || ''}`.toLowerCase();
      const gedetecteerd = tekst.includes('herhalen') || tekst.includes('jaarrecept');
      if (gedetecteerd) {
        const datum = new Date();
        datum.setDate(datum.getDate() + 364);
        // Formaat exact zoals gespecificeerd: M/D/YYYY, geen voorloopnullen
        return { waarde: `${datum.getMonth() + 1}/${datum.getDate()}/${datum.getFullYear()}`, gedetecteerd: true };
      }
      return { waarde: v.iter || '', gedetecteerd: false };
    };
    const herhaalInfo = _bepaalHerhaalInfo(vers);

    // Bepaal welk medicijn er (standaard) wint, om de bijbehorende D/- en
    // S/-permutaties op te zoeken — zelfde prioriteitsregel als bouwRadioRij
    // zelf hanteert (laatste-order wint als die iets heeft, anders recept).
    // Geen fuzzy-match meer tegen het dropdown-assortiment — de rechterkant
    // toont en gebruikt letterlijk de uitgelezen medicijnnaam. _vindPermutaties()
    // hieronder doet zijn eigen (gewaarborgde) woord-matching puur om de
    // D/S-permutatielijsten op te zoeken, en bepaalt dus niet welke waarde
    // uiteindelijk in de samenvatting/order terechtkomt.
    const medicijnStartWaarde = vers.medicijn || '';
    const medicijnWinnaar = laatsteOrder?.medicijn || medicijnStartWaarde;
    const permutaties = _vindPermutaties(medicijnWinnaar) || { hoeveelheden: [], gebruik_opties: [], eenheid_type: 'tube' };

    // --- Bestelling-sectie: nu MET dezelfde radiorondjes-mechaniek als
    // hierboven, i.p.v. alleen ter vergelijking. Verschillen hier zijn vaak
    // schijnbaar (oude medicijn-omschrijving vs. verse OCR-tekst, tubes vs.
    // gram) — laat de gebruiker expliciet kiezen i.p.v. dat kunstmatig te
    // proberen gelijk te trekken. ---
    const bestellingRijen = [
      { label: 'Medicijn', prefix: 'R/', veldId: 'o-medicijn', isMedicijnSelect: true,
        dbWaarde: laatsteOrder?.medicijn || '', versWaarde: medicijnStartWaarde,
        versWeergave: vers.medicijn || '' },
      { label: 'Gebruik', prefix: 'S/', veldId: 'o-gebruiksaanwijzing', isGebruikSelect: true, permutaties,
        dbWaarde: laatsteOrder?.gebruiksaanwijzing || '', versWaarde: vers.gebruiksaanwijzing || '' },
      { label: 'Hoeveelheid', prefix: 'D/', veldId: 'o-hoeveelheid', isHoeveelheidSelect: true, permutaties,
        dbWaarde: laatsteOrder?.hoeveelheid || '', versWaarde: vers.hoeveelheid || '' },
      { label: 'Herhaalrecept', veldId: 'o-iter',
        dbWaarde: laatsteOrder?.iter || '', versWaarde: herhaalInfo.waarde,
        standaardRechts: herhaalInfo.gedetecteerd },
    ];

    const bestellingHtml = `
      <tr class="verg-sectie-kop"><td colspan="5">Bestelling</td></tr>
      ${laatsteOrder ? `<tr>
        <td class="verg-label">Laatste order</td><td></td>
        <td>#${laatsteOrder.wc_order_id} op ${laatsteOrder.wc_datum || '?'}</td><td></td>
        <td>${vers.recept_datum ? 'Receptdatum ' + vers.recept_datum : (laatsteOrder.recept_datum || '—')}</td>
      </tr>` : (window._huidigeOrderId ? `<tr>
        <td class="verg-label">Laatste order</td><td></td>
        <td colspan="3" style="color:var(--warn);font-weight:500;">Betreft nieuwe order, geen eerdere bekend</td>
      </tr>` : '')}
      ${bestellingRijen.map(bouwRadioRij).join('')}
      ${laatsteOrder ? `<tr>
        <td class="verg-label">Bedrag en Status</td><td></td>
        <td>€${laatsteOrder.wc_totaal || '—'} · ${laatsteOrder.wc_status || ''}</td><td></td><td>—</td>
      </tr>` : ''}`;

    // KEUZE-rij (klonen vs. aanpassen) is verwijderd — met de preview-stap
    // en de correcte verpakkingsgrootte-/product-ID-koppeling geeft 'Order
    // aanmaken' nu hetzelfde betrouwbare resultaat als klonen zou geven,
    // dus is er nog maar 1 knop nodig.

    const geldigBadgeHtml = vers.geldig === false
      ? '<span class="badge" style="background:#fdecea;color:var(--danger);display:inline-block;margin-bottom:4px;">⛔ Recept mogelijk verlopen</span>'
      : (vers.geldig === true ? '<span class="badge badge-ok" style="display:inline-block;margin-bottom:4px;">✓ Recept geldig</span>' : '');

    return `
      <div style="font-size:13px;font-weight:600;">${(p.voornaam || p.achternaam) ? `${p.voornaam || ''} ${p.achternaam || ''}` : 'Nieuwe patiënt'}</div>
      <div style="font-size:11px;color:var(--muted);margin-bottom:2px;">Orders: ${aantalOrders ?? 0}</div>
      ${geldigBadgeHtml}
      <table class="verg-tabel">
        <thead><tr>
          <th>VERGELIJK EN PAS AAN</th><th></th><th>UIT DATABASE</th><th></th><th>UIT EMAIL - RECEPT</th>
        </tr></thead>
        <tbody>
          ${radioRijenHtml}
          ${bestellingHtml}
          ${vers.big_nummer ? `<tr><td class="verg-label">BIG-nummer</td><td></td><td></td><td></td><td>${vers.big_nummer}</td></tr>` : ''}

        </tbody>
      </table>
      ${extraRegelsPaneelHtml()}
      <div style="margin-top:10px;display:flex;gap:12px;align-items:center;">
        <a href="/patient#${p.id || ''}" target="_blank" style="font-size:11px;color:var(--teal);">Bekijk patiëntdossier ↗</a>
        <a href="#" onclick="${lijstFnNaam}(window._laatsteKandidaten||[]); return false;" style="font-size:11px;color:var(--teal);">← Andere patiënt kiezen</a>
        ${vertrouwen != null ? `<span style="font-size:11px;color:var(--muted);margin-left:auto;">Vertrouwen: ${vertrouwen}%</span>` : ''}
      </div>`;
  }

  // --- Klik op een radiorondje in de vergelijkingstabel. 'selectSoort' is
  // '' (vrij tekstveld), 'medicijn', 'hoeveelheid' of 'gebruik' — voor de
  // drie dropdown-rijen moet de linkerkant-klik de database-waarde LETTERLIJK
  // overnemen (geen fuzzy-match, geen 'standaard'-permutatie), anders komt de
  // samenvatting niet overeen met de knop die aan staat. ---
  function _kiesVergRadio(bronEl, kant, naamGroep, veldId, waarde, isSplit, selectSoort) {
    const rij = bronEl.closest('tr');
    if (!rij) return;
    const radioCellen = rij.querySelectorAll('.verg-radio span');
    radioCellen.forEach(c => c.textContent = '○');
    bronEl.textContent = '●';

    if (isSplit) {
      if (kant === 'links') {
        const delen = (waarde || '').split(' ');
        const vEl = document.getElementById('o-voornaam'); if (vEl) vEl.value = delen[0] || '';
        const aEl = document.getElementById('o-achternaam'); if (aEl) aEl.value = delen.slice(1).join(' ') || '';
      }
      // Rechts bij de naam-rij: geen apart beheerd veld hier (bij een
      // bestaande patiënt is de rechterkant een niet-bewerkbaar streepje/
      // tekst, bij een nieuwe patiënt schrijven de losse invoervelden al
      // rechtstreeks naar o-voornaam/o-achternaam via _vergNaamGewijzigd) —
      // niets te doen.
      return;
    }

    if (!veldId) return;
    const hiddenEl = document.getElementById(veldId);

    if (selectSoort === 'medicijn' || selectSoort === 'hoeveelheid' || selectSoort === 'gebruik') {
      // Geen fuzzy-match en geen 'standaard'-permutatie: de LETTERLIJKE
      // waarde van de kant die nu is aangeklikt (database bij links,
      // uitgelezen recept bij rechts) wordt overgenomen — niet wat er
      // toevallig al in de dropdown staat. Dat voorkomt zowel de oude
      // 'verkeerd medicijn'-gok als het vastlopen op de linkerkant nadat
      // er eerder naar rechts geschakeld was: de dropdown wordt bij elke
      // klik destructief herbouwd, dus zonder de letterlijke waarde van
      // de aangeklikte kant hier opnieuw te gebruiken zou terugschakelen
      // niets meer doen (de oorspronkelijke andere kant was al overschreven).
      if (hiddenEl) hiddenEl.value = waarde || '';
      const cel = document.getElementById('cel-' + veldId);
      if (selectSoort === 'medicijn') {
        if (cel) {
          cel.innerHTML = _bouwMedicijnSelectHtml('verg-' + veldId, waarde || '',
            `_vergRechtsGewijzigd('${veldId}', this.value, '${naamGroep}'); _medicijnGewijzigd(this.value);`);
        }
        _medicijnGewijzigd(waarde || '');
      } else {
        const huidigMedicijn = document.getElementById('o-medicijn')?.value || '';
        const permutaties = _vindPermutaties(huidigMedicijn) || { hoeveelheden: [], gebruik_opties: [], eenheid_type: 'tube' };
        if (cel) {
          if (selectSoort === 'hoeveelheid') {
            cel.innerHTML = _bouwHoeveelheidSelectHtml('verg-' + veldId, waarde || '', permutaties,
              `_vergRechtsGewijzigd('${veldId}', this.value, '${naamGroep}')`);
          } else {
            cel.innerHTML = _bouwGebruikSelectHtml('verg-' + veldId + '-select', 'verg-' + veldId, waarde || '', permutaties, naamGroep);
          }
        }
      }
      return;
    }

    // Vrij tekstveld (geen dropdown) — links toont de databasewaarde en
    // maakt het rechter invoerveld leeg; rechts neemt gewoon over wat er nu
    // in het (eventueel met de hand aangepaste) rechter invoerveld staat.
    const zichtbaarEl = document.getElementById('verg-' + veldId);
    if (kant === 'links') {
      if (hiddenEl) hiddenEl.value = waarde || '';
      if (zichtbaarEl) zichtbaarEl.value = '';
    } else {
      if (hiddenEl) hiddenEl.value = (zichtbaarEl ? zichtbaarEl.value : '') || '';
    }
  }

  // --- Typen in het rechter (recept) veld: werkt automatisch het echte veld
  // bij en selecteert automatisch de rechter radio ---
  function _vergRechtsGewijzigd(veldId, waarde, naamGroep) {
    const el = document.getElementById(veldId);
    if (el) el.value = waarde;
    if (veldId === 'o-bsn') {
      const zichtbaarEl = document.getElementById('verg-o-bsn');
      if (zichtbaarEl) valideerBSNEmail(zichtbaarEl);
    }
    const radioCel = document.getElementById('radio-rechts-' + naamGroep);
    if (radioCel) {
      const rij = radioCel.closest('tr');
      if (rij) rij.querySelectorAll('.verg-radio span').forEach(c => c.textContent = '○');
      const span = radioCel.querySelector('span');
      if (span) span.textContent = '●';
    }
  }

  // --- Naam-invulvelden (alleen bij nieuwe patiënt, zie 'naamBewerkbaar')
  // schrijven rechtstreeks naar o-voornaam/o-achternaam. ---
  function _vergNaamGewijzigd(naamGroep) {
    const voorEl = document.getElementById('verg-o-voornaam');
    const achterEl = document.getElementById('verg-o-achternaam');
    const oVoornaamEl = document.getElementById('o-voornaam');
    const oAchternaamEl = document.getElementById('o-achternaam');
    if (oVoornaamEl) oVoornaamEl.value = voorEl?.value || '';
    if (oAchternaamEl) oAchternaamEl.value = achterEl?.value || '';
    const radioCel = document.getElementById('radio-rechts-' + naamGroep);
    if (radioCel) {
      const rij = radioCel.closest('tr');
      if (rij) rij.querySelectorAll('.verg-radio span').forEach(c => c.textContent = '○');
      const span = radioCel.querySelector('span');
      if (span) span.textContent = '●';
    }
  }

  // --- Wisseling in de Gebruik-dropdown: bij 'Anders, nl:' het vrije
  // tekstveld tonen en leeg laten voor eigen invoer; bij een vaste S/-code
  // het tekstveld verbergen en de code direct doorzetten. ---
  function _gebruikDropdownGewijzigd(tekstId, gekozenWaarde, naamGroep) {
    const tekstEl = document.getElementById(tekstId);
    if (gekozenWaarde === _GEBRUIK_ANDERS_WAARDE) {
      if (tekstEl) { tekstEl.style.display = 'block'; tekstEl.value = ''; tekstEl.focus(); }
      _vergRechtsGewijzigd('o-gebruiksaanwijzing', '', naamGroep);
    } else {
      if (tekstEl) { tekstEl.style.display = 'none'; tekstEl.value = ''; }
      _vergRechtsGewijzigd('o-gebruiksaanwijzing', gekozenWaarde, naamGroep);
    }
  }

  // --- Ververst de Hoeveelheid- en Gebruik-dropdowns zodra het medicijn
  // wisselt (via de select of via terugklikken naar de databasekant).
  //
  // BELANGRIJK: dit mag de knop die de apotheker al heeft gezet (links/
  // database of rechts/uitgelezen) niet stilzwijgend overschrijven met een
  // 'standaard' permutatie. Welk medicijn er ook gekozen wordt, de al
  // actieve hoeveelheid/gebruik-waarde blijft gewoon staan — alleen als er
  // nog HELEMAAL geen waarde is (nieuwe rij, leeg) kiezen we een default. ---
  function _medicijnGewijzigd(nieuweMedicijnNaam) {
    const zet = (id, waarde) => { const el = document.getElementById(id); if (el) el.value = waarde || ''; };
    const permutaties = _vindPermutaties(nieuweMedicijnNaam) || { hoeveelheden: [], gebruik_opties: [], eenheid_type: 'tube' };

    const hoeveelheidCel = document.getElementById('cel-o-hoeveelheid');
    if (hoeveelheidCel && window._hoeveelheidNaamGroep) {
      const naamGroep = window._hoeveelheidNaamGroep;
      const huidigeWaarde = document.getElementById('o-hoeveelheid')?.value || '';
      if (permutaties.hoeveelheden.length > 0) {
        const eenheid = _eenheidLabel(permutaties.eenheid_type);
        const behoudenWaarde = huidigeWaarde || `${permutaties.hoeveelheden[0]} ${eenheid}`;
        hoeveelheidCel.innerHTML = _bouwHoeveelheidSelectHtml('verg-o-hoeveelheid', behoudenWaarde, permutaties,
          `_vergRechtsGewijzigd('o-hoeveelheid', this.value, '${naamGroep}')`);
        zet('o-hoeveelheid', behoudenWaarde);
      } else if (huidigeWaarde) {
        // Geen permutatiedata voor dit medicijn, maar er stond al een waarde
        // (links of rechts gekozen) — die blijven tonen, niet leegmaken.
        hoeveelheidCel.innerHTML = `<span class="verg-waarde-recept"><input type="text" id="verg-o-hoeveelheid" value="${huidigeWaarde.replace(/"/g,'&quot;')}"
          oninput="_vergRechtsGewijzigd('o-hoeveelheid', this.value, '${naamGroep}')"></span>`;
      } else {
        // Geen permutatiedata voor dit medicijn — terugval naar vrij tekstveld
        hoeveelheidCel.innerHTML = `<span class="verg-waarde-recept"><input type="text" id="verg-o-hoeveelheid" value=""
          oninput="_vergRechtsGewijzigd('o-hoeveelheid', this.value, '${naamGroep}')"></span>`;
        zet('o-hoeveelheid', '');
      }
    }

    const gebruikCel = document.getElementById('cel-o-gebruiksaanwijzing');
    if (gebruikCel && window._gebruikNaamGroep) {
      const naamGroep = window._gebruikNaamGroep;
      const huidigeGebruikWaarde = document.getElementById('o-gebruiksaanwijzing')?.value || '';
      const standaardOptie = permutaties.gebruik_opties.find(g => g.is_standaard) || permutaties.gebruik_opties[0];
      const behoudenWaarde = huidigeGebruikWaarde || (standaardOptie ? standaardOptie.code : '');
      gebruikCel.innerHTML = _bouwGebruikSelectHtml('verg-o-gebruiksaanwijzing-select', 'verg-o-gebruiksaanwijzing', behoudenWaarde, permutaties, naamGroep);
      zet('o-gebruiksaanwijzing', behoudenWaarde);
    }
  }

  // --- Simpele veldkoppeling voor de Bestelling-sectie (geen radio's daar) ---
  function zet2(veldId, waarde) {
    const el = document.getElementById(veldId);
    if (el) el.value = waarde;
  }

  // --- Zoekt kandidaten op basis van (recept- of e-mailtekst-)velden en toont het resultaat ---
  // (kiesKandidaatBijlage/toonKandidatenLijstBijlage bewaren zelf al de bestaande inhoud)
  async function _zoekKandidatenViaBijlage(velden) {
    if (!(velden.naam || velden.bsn || velden.email || velden.telefoon)) return;
    window._zoekEmailAnalyse = {
      naam: velden.naam || '',
      medicijn: velden.medicijn || '', bsn: velden.bsn, geboortedatum: velden.geboortedatum,
      telefoon: velden.telefoon, email: velden.email, woonplaats: velden.woonplaats, straat: velden.straat,
      hoeveelheid: velden.hoeveelheid || '', agb_code: velden.agb_code || '',
      voorschrijver: velden.voorschrijver || '',
      geldig: velden.geldig, big_nummer: velden.big_nummer || '', postcode: velden.postcode || '',
    };
    try {
      const resK = await fetch('/api/identificeer-patient-kandidaten', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify(velden)
      });
      const dataK = await resK.json();
      const kandidaten = dataK.kandidaten || [];
      window._laatsteKandidaten = kandidaten;

      if (kandidaten.length === 1 && kandidaten[0].id) {
        await kiesKandidaatBijlage(kandidaten[0].id, kandidaten[0]);
      } else if (kandidaten.length > 1) {
        toonKandidatenLijstBijlage(kandidaten);
      } else {
        // 0 kandidaten — nieuwe patiënt. Zelfde gedeelde functie als de
        // 'geen van deze'-link in de kandidatenlijst.
        toonNieuwePatientTabel('toonKandidatenLijstBijlage');
      }
    } catch(e) {
      console.log('Kandidaten zoeken fout:', e);
    }
  }

  // --- Toont de kandidatenlijst binnen het (al aanwezige) kandidatenKeuze-blok van de bijlage-flow ---
  function toonKandidatenLijstBijlage(kandidaten) {
    const el = document.getElementById('kandidatenKeuze');
    const html = `
      <div style="padding:10px;background:var(--teal-lt);border-radius:8px;margin-bottom:12px;border:1px solid var(--border);">
        ${bouwKandidatenLijstHtml(kandidaten, 'kiesKandidaatBijlage')}
      </div>`;
    if (el) {
      el.outerHTML = html.replace('<div style=', '<div id="kandidatenKeuze" style=');
    } else {
      const bestaandeInhoud = document.getElementById('uitgelezenInhoud').innerHTML;
      document.getElementById('uitgelezenInhoud').innerHTML = html.replace('<div style=', '<div id="kandidatenKeuze" style=') + bestaandeInhoud;
    }
  }

  // --- Kandidaat gekozen in de bijlage/OCR-flow: voegt dossier TOE boven de bestaande receptweergave ---
  async function kiesKandidaatBijlage(patientId, kandidaat) {
    const kandidatenKeuzeEl = document.getElementById('kandidatenKeuze');
    if (kandidatenKeuzeEl) kandidatenKeuzeEl.innerHTML = '<div class="laden-tekst"><span class="spinner-klein"></span>Dossier laden…</div>';

    const medicijnHint = window._zoekEmailAnalyse?.medicijn || '';
    const res = await haalDossierHtml(patientId, kandidaat, medicijnHint, 'toonKandidatenLijstBijlage');
    const p = res.patient || {};

    const dossierBlok = `
      <div id="kandidatenKeuze" style="padding:10px;background:var(--teal-lt);border-radius:8px;margin-bottom:12px;border:1px solid var(--border);">
        ${res.html}
      </div>`;

    // ALTIJD de volledige uitgelezenInhoud vervangen (niet alleen het
    // kandidatenKeuze-blokje zelf) — anders blijft een eventuele oudere ruwe
    // recept-samenvatting (toonUitgelezenData) er in de "meerdere kandidaten
    // -> kiezen"-route alsnog omheen staan, ook al is dat blokje zelf ververst.
    document.getElementById('uitgelezenInhoud').innerHTML = dossierBlok;

    // Aanvullen van het orderformulier met DB-data als die rijker is dan wat het recept al gaf
    if (res.ok && p.id) {
      if (p.bsn) prefillVeld('bsn', p.bsn);
      if (p.geboortedatum) prefillVeld('geboortedatum', p.geboortedatum);
      if (p.email) prefillVeld('email', p.email);
      if (p.telefoon) prefillVeld('telefoon', p.telefoon);
      if (p.adres) prefillVeld('straat', p.adres);
    }
  }

  // --- Verstuurt de bestelgegevens naar de klant, ZONDER de orderstatus te
  // wijzigen — de klant moet mogelijk nog betalen. ---
  // --- Leesbare weergave van een SmartHUB-verstrekkingsverzoek-JSON ---
  // Puur een render-functie (JSON in, HTML-string uit) — geen afhankelijkheid
  // van DOM-ids of een specifieke pagina, dus vrij herbruikbaar zodra Balie/
  // e-mail ook een verstrekkingsverzoek gaan aanmaken.
  function bouwVerstrekkingsverzoekPreview(json) {
    const client = json.client || {};
    const item = (json.items || [])[0] || {};
    const artikel = item.article || {};
    const voorschrift = item.prescription || {};
    const voorschrijver = voorschrift.prescriber || {};
    const levering = json.delivery || {};
    const adres = levering.address || {};
    const contacten = client.contacts || [];
    const email = contacten.find(c => c.type === 'Email')?.value;
    const telefoon = contacten.find(c => c.type === 'Phone')?.value;

    // label = weergavenaam, veld = de JSON-sleutel (grijs, klein, tussen
    // haakjes) — zodat in één oogopslag te zien is welke waarde naar welk
    // veld in het daadwerkelijk verstuurde bericht gaat.
    const rij = (label, veld, waarde, kritiek) => {
      const leeg = !waarde || !String(waarde).trim();
      const stijl = leeg && kritiek ? 'color:var(--danger);font-weight:600;' : '';
      return `<div style="display:grid;grid-template-columns:170px 1fr;gap:6px;padding:3px 0;font-size:12px;">
        <span style="color:var(--muted)">${label} <span style="color:#aaa;font-size:10px;">(${veld})</span></span>
        <span style="${stijl}">${leeg ? '— ontbreekt' : waarde}</span>
      </div>`;
    };
    const kaart = (titel, inhoud) => `
      <div style="background:var(--cream);border-radius:8px;padding:12px 14px;margin-bottom:12px;">
        <div style="font-size:11px;font-weight:700;color:var(--teal-dk);text-transform:uppercase;letter-spacing:0.05em;margin-bottom:6px;">${titel}</div>
        ${inhoud}
      </div>`;

    return `
      ${kaart('Order', rij('Ordernummer', 'code', json.code, true) +
        rij('Organisatie', 'organizationCode', json.organizationCode, true) +
        rij('Systeem', 'system', json.system, false))}
      ${kaart('Patiënt', rij('Code (referentie)', 'client.code', client.code, false) +
        rij('Voorletters', 'client.initials', client.initials, false) +
        rij('Voornaam', 'client.firstname', client.firstname, true) +
        rij('Achternaam', 'client.surname', client.surname, true) +
        rij('Volledige naam', 'client.name', client.name, true) +
        rij('Geboortedatum', 'client.dateOfBirth', client.dateOfBirth, true) +
        rij('BSN', 'client.socialSecurityNumber', client.socialSecurityNumber, true) +
        rij('E-mail', 'client.contacts[Email]', email, false) +
        rij('Telefoon', 'client.contacts[Phone]', telefoon, false))}
      ${kaart('Medicatie &amp; voorschrijver', rij('Medicijn', 'items[0].article.name', artikel.name, true) +
        rij('Artikelcode', 'items[0].article.code', artikel.code, true) +
        rij('Aantal', 'items[0].quantity.value', item.quantity?.value, true) +
        rij('Voorschrift-nummer', 'items[0].prescription.code', voorschrift.code, false) +
        rij('Voorschriftdatum', 'items[0].prescription.date', voorschrift.date, false) +
        rij('Voorschrijver', 'items[0].prescription.prescriber.name', voorschrijver.name, true) +
        rij('AGB-code', 'items[0].prescription.prescriber.code', voorschrijver.code, true))}
      ${kaart('Bezorgadres', rij('Straat', 'delivery.address.line', adres.line, true) +
        rij('Postcode', 'delivery.address.postalCode', adres.postalCode, true) +
        rij('Plaats', 'delivery.address.city', adres.city, true) +
        rij('Verzendmethode', 'delivery.code', levering.code, false))}`;
  }

  async function verstuurNaarKlant(orderId) {
    const btn = document.getElementById('btnVerstuurKlant');
    if (btn) { btn.disabled = true; btn.textContent = '⏳ Bezig…'; }
    try {
      const resp = await fetch(`/api/order/${orderId}/verstuur-naar-klant`, { method: 'POST' });
      const result = await resp.json();
      if (result.ok) {
        if (btn) { btn.textContent = '✓ Verstuurd naar klant'; btn.style.color = 'var(--success)'; btn.style.borderColor = 'var(--success)'; }
      } else {
        if (btn) { btn.disabled = false; btn.textContent = '✉ Stuur bestelgegevens naar klant'; }
        alert(`⚠ Kon niet versturen: ${result.fout || 'onbekende fout'}`);
      }
    } catch(e) {
      if (btn) { btn.disabled = false; btn.textContent = '✉ Stuur bestelgegevens naar klant'; }
      alert(`⚠ Kon niet versturen (netwerkfout): ${e.message}`);
    }
  }

  // --- Permutatiedata (D/- en S/-opties per medicijn) één keer ophalen ---
  window._medicijnPermutaties = [];
  async function laadMedicijnPermutaties() {
    try {
      const resp = await fetch('/api/medicijn-permutaties');
      if (!resp.ok) {
        console.error(`Kon medicijn-permutaties niet laden: HTTP ${resp.status} (${resp.status === 404 ? 'endpoint bestaat niet — mogelijk draait er een oudere versie van main.py op de server' : resp.status === 401 ? 'niet ingelogd' : 'onbekende fout'})`);
        window._medicijnPermutaties = [];
        return;
      }
      const data = await resp.json();
      window._medicijnPermutaties = data.medicijnen || [];
    } catch(e) {
      console.error('Kon medicijn-permutaties niet laden (antwoord was geen geldige JSON):', e);
      window._medicijnPermutaties = [];
    }
  }

  // --- Zoekt de permutatiedata bij een gekozen medicijnnaam (dezelfde
  // beproefde woord-overlap-matching als het medicijn-dropdown zelf) ---
  function _vindPermutaties(medicijnNaam) {
    if (!medicijnNaam || !window._medicijnPermutaties.length) return null;
    const schoon = _ontleedAccent(medicijnNaam);
    for (const m of window._medicijnPermutaties) {
      const namen = [m.naam_canoniek, m.naam_woocommerce, m.naam_smarthub].filter(Boolean);
      if (namen.some(n => _ontleedAccent(n) === schoon)) return m;
    }
    const kandidaatNamen = window._medicijnPermutaties.map(m => m.naam_canoniek || m.naam_woocommerce || m.naam_smarthub);
    const treffer = _besteNaamMatch(medicijnNaam, kandidaatNamen);
    if (!treffer) return null;
    return window._medicijnPermutaties.find(m => (m.naam_canoniek || m.naam_woocommerce || m.naam_smarthub) === treffer) || null;
  }

// ---- Zorgmail: badge + melding bij nieuw bericht (op elke pagina) ----
(function () {
  if (location.pathname.indexOf('/zorgmail') === 0) return;   // de Zorgmail-pagina doet dit zelf
  var link = document.querySelector('a[href="/zorgmail"]');
  if (!link) return;
  var badge = document.createElement('span');
  badge.style.cssText = 'display:none;background:#e74c3c;color:#fff;font-size:10px;font-weight:600;border-radius:9px;padding:1px 6px;margin-left:6px;';
  link.appendChild(badge);
  function sg(k) { try { return sessionStorage.getItem(k); } catch (e) { return null; } }
  function ss(k, v) { try { sessionStorage.setItem(k, v); } catch (e) {} }
  function controleer() {
    fetch('/api/zorgmail/status').then(function (r) { return r.json(); }).then(function (s) {
      var open = (s.open !== undefined) ? s.open : s.nieuw;   // nieuw + al geopend, nog niet verwerkt
      badge.style.display = open ? '' : 'none'; badge.textContent = open || '';
      var vorige = sg('zm_laatste_id');
      if (vorige !== null && s.nieuwste_id > parseInt(vorige, 10)) {
        var t = document.createElement('div');
        t.style.cssText = 'position:fixed;right:18px;bottom:18px;background:#1d5c5c;color:#fff;padding:12px 16px;border-radius:10px;box-shadow:0 6px 20px rgba(0,0,0,.25);font:13px sans-serif;cursor:pointer;z-index:9999;';
        t.innerHTML = '<b>\uD83D\uDCE8 Nieuw Zorgmail-bericht</b><br>Klik om de inbox te openen';
        t.onclick = function () { location.href = '/zorgmail'; };
        document.body.appendChild(t); setTimeout(function () { t.remove(); }, 12000);
      }
      ss('zm_laatste_id', String(s.nieuwste_id || 0));
    }).catch(function () {});
  }
  controleer(); setInterval(controleer, 20000);
})();

// ---- Opmerkingen ("actie nodig") bij orders en e-mails: gedeeld door Orders en E-mails ----
// Per order/e-mail kan één actieve opmerking staan (reden + toelichting). Die staat in de database,
// dus ook andere gebruikers zien het 🔔 in de lijst; iedereen kan het weer weghalen.
// Pagina's koppelen zich via window.opmGewijzigd = function (type, id) { ...lijst bijwerken... }.
const OPM_REDENEN = {
  order: ['Geen (herhaal)recept gevonden', 'Bestelling klopt niet met recept', 'Recept is/wordt door arts gestuurd', 'Anders'],
  email: ['Geen (herhaal)recept toegevoegd of gevonden', 'Geen e-mail of telefoonnummer bekend', 'Garantiebestelling n.a.v. klacht', 'Betreft geen bestelling maar vraag', 'Anders']
};
const _opmData = { order: {}, email: {} };
const _opmHuidig = { type: null, id: null, container: null, formulier: false };

(function () {
  const st = document.createElement('style');
  st.textContent = `
    .opm-badge { font-size:10px; font-weight:600; padding:2px 7px; border-radius:10px; background:#fdecea; color:#c0392b; }
    .opm-box { margin:8px 10px 0; border:1px solid #e6b8b2; background:#fff7f6; border-radius:8px; padding:7px 10px; font-size:12px; flex-shrink:0; }
    .opm-box.leeg { border:1px dashed var(--border, #dde8e8); background:white; }
    .opm-kop { font-size:11px; font-weight:600; color:#c0392b; margin-bottom:3px; }
    .opm-meta { font-size:10px; color:#7a9a9a; margin-top:2px; }
    .opm-box select, .opm-box input { width:100%; padding:4px 6px; margin-top:4px; border:1px solid #dde8e8; border-radius:5px; font-family:inherit; font-size:12px; }
    .opm-knoppen { display:flex; gap:6px; margin-top:6px; align-items:center; flex-wrap:wrap; }
    .opm-knoppen button { font-family:inherit; font-size:11px; padding:4px 10px; border-radius:5px; cursor:pointer; border:1px solid #2a7f7f; background:white; color:#2a7f7f; }
    .opm-knoppen button.hoofd { background:#2a7f7f; color:white; }
    .opm-knoppen button.gevaar { border-color:#c0392b; color:#c0392b; }
    .opm-fout { color:#c0392b; font-size:11px; }
    .email-item.heeft-opm, .order-item.heeft-opm { box-shadow: inset 3px 0 0 #e74c3c; }
  `;
  document.head.appendChild(st);
})();

function _opmEsc(v) {
  return String(v == null ? '' : v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
function opmGebruiker(nieuw) {
  try {
    if (nieuw !== undefined) localStorage.setItem('farmamed_gebruiker', nieuw);
    return localStorage.getItem('farmamed_gebruiker') || '';
  } catch (e) { return nieuw || ''; }
}
function opmGet(type, id) { return (_opmData[type] || {})[String(id)] || null; }

// Haalt alle actieve opmerkingen van één soort op. Geeft true terug als er iets veranderd is t.o.v. de vorige keer.
async function opmLaad(type) {
  try {
    const d = await (await fetch('/api/opmerkingen?type=' + encodeURIComponent(type))).json();
    const nieuw = d.opmerkingen || {};
    const veranderd = JSON.stringify(nieuw) !== JSON.stringify(_opmData[type]);
    _opmData[type] = nieuw;
    return veranderd;
  } catch (e) { return false; }
}
function opmAantal(type) { return Object.keys(_opmData[type] || {}).length; }

// Klein label voor in de lijst (leeg als er geen opmerking is)
function opmBadgeHtml(type, id) {
  const o = opmGet(type, id);
  if (!o) return '';
  const tip = [o.categorie, o.tekst].filter(Boolean).join(' — ') + (o.door ? ' (' + o.door + ')' : '');
  return `<span class="opm-badge" title="${_opmEsc(tip)}">🔔 ${_opmEsc(o.categorie || o.tekst || 'Opmerking')}</span>`;
}

// Het paneel in het linkerdeel van het detailscherm
function opmToonPaneel(type, id, containerId) {
  _opmHuidig.type = type; _opmHuidig.id = String(id); _opmHuidig.container = containerId; _opmHuidig.formulier = false;
  opmRenderPaneel();
}
function opmRenderPaneel(fout) {
  const el = document.getElementById(_opmHuidig.container);
  if (!el) return;
  const { type, id } = _opmHuidig;
  const o = opmGet(type, id);
  const redenen = OPM_REDENEN[type] || ['Anders'];
  if (o && !_opmHuidig.formulier) {
    el.innerHTML = `<div class="opm-box"><div class="opm-kop">🔔 Actie nodig</div>
      <div><b>${_opmEsc(o.categorie)}</b>${o.tekst ? ' — ' + _opmEsc(o.tekst) : ''}</div>
      <div class="opm-meta">${o.door ? _opmEsc(o.door) + ' · ' : ''}${_opmEsc(o.op)}</div>
      <div class="opm-knoppen"><button class="hoofd" onclick="opmOplos()">✓ Opgelost — weghalen</button>
        <button onclick="opmFormulier(true)">✎ Wijzigen</button><span class="opm-fout">${_opmEsc(fout || '')}</span></div></div>`;
  } else if (_opmHuidig.formulier || o) {
    el.innerHTML = opmFormulierHtml(redenen, o, fout);
  } else {
    el.innerHTML = `<div class="opm-box leeg"><div class="opm-knoppen" style="margin-top:0"><button onclick="opmFormulier(true)">🔔 Opmerking plaatsen (actie nodig)</button></div></div>`;
  }
}
function opmFormulierHtml(redenen, o, fout) {
  const gekozen = o ? o.categorie : '';
  return `<div class="opm-box"><div class="opm-kop">🔔 Wat moet er nog gebeuren?</div>
    <select id="opmReden"><option value="">— Kies reden —</option>${redenen.map(r => `<option value="${_opmEsc(r)}"${r === gekozen ? ' selected' : ''}>${_opmEsc(r)}</option>`).join('')}</select>
    <input id="opmTekst" placeholder="Toelichting (verplicht bij 'Anders')" maxlength="500" value="${_opmEsc(o ? o.tekst : '')}">
    <input id="opmDoor" placeholder="Jouw naam of initialen (optioneel)" maxlength="40" value="${_opmEsc(opmGebruiker())}">
    <div class="opm-knoppen"><button class="hoofd" onclick="opmPlaats()">🔔 Plaatsen</button>
      <button onclick="opmFormulier(false)">Annuleren</button><span class="opm-fout">${_opmEsc(fout || '')}</span></div></div>`;
}
function opmFormulier(aan) { _opmHuidig.formulier = !!aan; opmRenderPaneel(); }

async function opmPlaats() {
  const { type, id } = _opmHuidig;
  const categorie = (document.getElementById('opmReden') || {}).value || '';
  const tekst = ((document.getElementById('opmTekst') || {}).value || '').trim();
  const door = ((document.getElementById('opmDoor') || {}).value || '').trim();
  if (!categorie && !tekst) return opmRenderPaneel('Kies een reden of typ een opmerking');
  if (categorie === 'Anders' && !tekst) return opmRenderPaneel("Vul bij 'Anders' een toelichting in");
  opmGebruiker(door);
  try {
    const r = await (await fetch('/api/opmerking', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ type, id, categorie, tekst, door }) })).json();
    if (!r.ok) return opmRenderPaneel(r.fout || 'Opslaan mislukt');
    await opmLaad(type);
    _opmHuidig.formulier = false; opmRenderPaneel();
    if (typeof window.opmGewijzigd === 'function') window.opmGewijzigd(type, id);
  } catch (e) { opmRenderPaneel('Opslaan mislukt: ' + e.message); }
}
async function opmOplos() {
  const { type, id } = _opmHuidig;
  try {
    const r = await (await fetch('/api/opmerking/oplossen', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ type, id, door: opmGebruiker() }) })).json();
    if (!r.ok) return opmRenderPaneel(r.fout || 'Weghalen mislukt');
    await opmLaad(type);
    _opmHuidig.formulier = false; opmRenderPaneel();
    if (typeof window.opmGewijzigd === 'function') window.opmGewijzigd(type, id);
  } catch (e) { opmRenderPaneel('Weghalen mislukt: ' + e.message); }
}

// ---- Rode bolletjes in het menu: Orders (nog geen verstrekking) en E-mails (nog in de inbox) ----
(function () {
  var badges = {};
  ['orders', 'emails'].forEach(function (naam) {
    var link = document.querySelector('a[href="/' + naam + '"]');
    if (!link) return;
    var b = document.createElement('span');
    b.style.cssText = 'display:none;background:#e74c3c;color:#fff;font-size:10px;font-weight:600;border-radius:9px;padding:1px 6px;margin-left:6px;';
    link.appendChild(b); badges[naam] = b;
  });
  if (!Object.keys(badges).length) return;
  function ververs() {
    fetch('/api/tellers').then(function (r) { return r.json(); }).then(function (t) {
      Object.keys(badges).forEach(function (naam) {
        var n = t[naam] || 0;
        badges[naam].style.display = n ? '' : 'none';
        badges[naam].textContent = n || '';
      });
    }).catch(function () {});
  }
  window.verversTellers = ververs;
  ververs(); setInterval(ververs, 30000);
})();
