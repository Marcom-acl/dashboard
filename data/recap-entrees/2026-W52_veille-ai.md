---
agent: veille-ai
semaine: 2026-W52
run_le: 2026-12-21T05:10:00+01:00
statut: ok
perimetre: "Veille IA et Marcom, 14 au 20 déc. 2026"
sources_consultees: 12
sources_en_erreur: 4
---

## Faits marquants
1. OpenAI lance ChatGPT for Marketing, un espace de travail marketing connecté à Adobe, Canva, HubSpot et Salesforce. Tester l'outil sur un cas d'usage limité (brief de campagne, e-mail membre) avant tout déploiement plus large à l'équipe Marcom. [Source](https://www.adweek.com/media/with-chatgpt-for-marketing-openai-makes-a-direct-play-for-the-marketing-department/)
2. Salesforce lance trois agents IA pour les associations à but non lucratif, dont un agent de brief pré-rendez-vous donateur basé sur l'historique et la probabilité de renouvellement. S'en inspirer pour esquisser un futur scoring de fidélisation des membres ACL, indépendamment de l'éditeur CRM retenu. [Source](https://www.salesforce.com/news/stories/nonprofit-fundraising-agents/)
3. Meta étend les Communautés Threads avec découverte par IA, vote de sujets et "community cards". À suivre comme canal potentiel d'échange entre membres ACL, sans investissement immédiat tant que les chiffres restent non confirmés par Meta. [Source](https://futurumgroup.com/insights/threads-builds-a-community-graph-with-ai-at-its-core/)
4. Canva remplace son assistant IA par l'agent de design Cora, capable de gérer un projet complet à partir d'une conversation, avec une réduction de coût de service annoncée jusqu'à 95%. À tester sur l'abonnement Canva de l'équipe, avec validation humaine systématique avant diffusion. [Source](https://9to5mac.com/2026/12/08/canva-introduces-cora-its-next-generation-ai-design-agent/)

## Alertes
- Aucune.

## Decisions attendues du manager
- Faut-il lancer un pilote de scoring de fidélisation des membres inspiré du Donor Engagement Agent de Salesforce (brief pré-rendez-vous, probabilité de renouvellement) ? Recommandation : oui, en commençant par un cas d'usage simple de relance avant échéance, avec les données déjà disponibles dans le CRM actuel, sans attendre un changement d'éditeur.
- Faut-il autoriser un test de ChatGPT for Marketing ou de Canva Cora par l'équipe Marcom ? Recommandation : oui pour un test cadré sur un seul cas d'usage chacun, avec validation humaine systématique et vérification des conditions de confidentialité avant toute connexion à des données membres.

## Chiffres cles
| Indicateur | Valeur | Semaine précédente |
|---|---|---|
| Fiches ajoutées | 4 | 8 |
| Fiches NOTABLE | 2 | 2 |
| Fiches par thème | IA 1, CRM 1, Social 1, Design 1 | IA 2, CRM 2, Social 2, Design 2 |

## Limites du run
- Entrée écrite par la routine cloud à partir de la veille du run. Comme les semaines précédentes, l'environnement cloud restreint l'accès réseau sortant : les tentatives d'ouverture directe de www.salesforce.com, www.cmswire.com, www.vktr.com et futurumgroup.com ont échoué par résolution DNS (4 échecs), seuls les domaines Anthropic ont pu être ouverts directement. La vérification des faits et des URL s'est donc appuyée sur les extraits détaillés renvoyés par l'outil de recherche web, avec recoupement systématique entre plusieurs sources par fiche. La déduplication a écarté de nombreuses pistes déjà couvertes lors d'éditions précédentes (nouvel assistant Firefly d'Adobe, Hootsuite Vigil, ROI Jasper, rapport iMIS, Canva Brand Intelligence, zeroheight/design systems), ce qui a limité le nombre de nouveautés réellement inédites cette semaine malgré un volume de recherche important sur les 4 thèmes.
