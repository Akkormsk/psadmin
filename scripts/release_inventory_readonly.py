import os,json,hashlib
from pathlib import Path
from django.apps import apps
from django.db import connection,transaction
from django.db.models import Sum,Count
from django.db.migrations.recorder import MigrationRecorder
from django.conf import settings

def digest(v): return hashlib.sha256(json.dumps(v,sort_keys=True,default=str).encode()).hexdigest()
with transaction.atomic():
 with connection.cursor() as cursor:
  cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
  cursor.execute('SELECT transaction_timestamp()')
  captured_at=str(cursor.fetchone()[0])
 tables=set(connection.introspection.table_names())
 output={'captured_at':captured_at,'database_vendor':connection.vendor,'migrations':list(MigrationRecorder.Migration.objects.order_by('app','name').values_list('app','name')),'models':{},'flags':{},'versions':{}}
 for model in apps.get_models():
  if not model._meta.managed or model._meta.proxy or model._meta.db_table not in tables:continue
  label=model._meta.label
  row={'table':model._meta.db_table,'count':model.objects.count(),'fields':[f.name for f in model._meta.concrete_fields]}
  money=[f for f in model._meta.concrete_fields if f.get_internal_type()=='DecimalField']
  if model._meta.app_label in {'calculator','finance','cash','payroll'} or model._meta.model_name in {'order','orderestimate','orderline','tenderestimate','tenderline'}:
   row['row_fingerprints']={str(r['id']):digest(r) for r in model.objects.order_by('pk').values().iterator()}
  if money:
   row['money_fingerprints']={f.name:digest(model.objects.aggregate(total=Sum(f.name))) for f in money}
  relations={}
  for f in model._meta.concrete_fields:
   if not f.is_relation or not getattr(f,'many_to_one',False):continue
   relations[f.name]={'null':model.objects.filter(**{f.name+'__isnull':True}).count()}
  if relations:row['relations']=relations
  if model._meta.model_name in {'tenderestimate','orderestimate','tenderline','orderline','estimate','tender','order','tendercomputejob','pullrun','eisintakerun','intakesourcerun'}:
   for f in model._meta.concrete_fields:
    if f.name in {'status','source','outcome_status'}:
     row[f.name+'_counts']=list(model.objects.values(f.name).annotate(count=Count('pk')).order_by(f.name))
  if model._meta.model_name=='eisintakesettings':
   cfg=model.objects.values('enabled','controller').first()
   row['controller_state']={'enabled':cfg['enabled'],'activation_verified':cfg['controller'].get('activation_verified'),'authorized_sources':cfg['controller'].get('authorized_sources')} if cfg else None
  output['models'][label]=row
 # A strict order match must include owner, number and saved totals across
 # the application-label change. A mismatch needs review, not a guessed link.
 order_model=next((m for m in apps.get_models() if m._meta.model_name=='order'
   and m._meta.app_label in {'orders','tenders'} and m._meta.db_table in tables),None)
 order_links={}
 if order_model:
  for order in order_model.objects.order_by('pk'):
   signatures=list(order.estimates.order_by('owner__username','order_number','pk').values_list(
     'owner__username','order_number','summary_snapshot'))
   if signatures:order_links[order.pk]=digest(signatures)
 output['order_link_identities']=order_links
 # Board links are inventoried separately from shop/tender records; identical IDs
 # in different databases don't establish that the linked record is the same.
 try:
  board_model=apps.get_model('tenders','WorkBoard')
  card_model=apps.get_model('tenders','WorkBoardCard')
 except LookupError:
  board_model=card_model=None
 if board_model and board_model._meta.db_table in tables:
  output['board_dependencies']=[]
  has_order=any(f.name=='order' for f in card_model._meta.concrete_fields)
  links=['tender','task']+(['order'] if has_order else [])
  for board in board_model.objects.select_related('created_by').order_by('pk'):
   cards=[]
   for card in board.cards.select_related(*links).order_by('pk'):
    subject=next(kind for kind in links if getattr(card,kind+'_id'))
    obj=getattr(card,subject)
    identity=None
    if subject=='tender':identity=digest((obj.law,obj.purchase_number))
    if subject=='order':identity=order_links.get(obj.pk)
    cards.append(dict(id=card.pk,column=card.column_id,subject=subject,subject_id=obj.pk,identity=identity))
   output['board_dependencies'].append(dict(id=board.pk,name=board.name,owner=digest(board.created_by.username),
     columns=list(board.columns.order_by('position','pk').values_list('pk','position')),cards=cards))
 tender=apps.get_model('tender_selection','Tender')
 output['won_tender_links']=[dict(id=obj.pk,state=obj.status,archived=obj.archived_at is not None,
   identity=digest((obj.law,obj.purchase_number))) for obj in tender.objects.filter(outcome_status=tender.OUTCOME_WON).order_by('pk')]
 for key in ['MODULBANK_AUTOSYNC_ENABLED','OASIS_AUTOSYNC_ENABLED','EIS_NETPROBE_ON_START','TENDER_AUTOPULL_ENABLED','TENDER_AUTOPULL_WEB_ENABLED','TENDER_DISCOVERY_BACKGROUND_ENABLED','EAT_PULL_ENABLED','EIS_DIRECT_INTAKE','GOSPLAN_API_DISABLED','TENDER_DISCOVERY_ROLE','CALCULATION_V2_AUTO_INTAKE_ENABLED','CALCULATION_V2_SOURCE_MEMORY_ENABLED']:
  output['flags'][key]={'env':os.environ.get(key),'setting':getattr(settings,key,None)}
 for filename in ['/app/.twin-version','/app/.release-sha']:
  p=Path(filename)
  if p.is_file(): output['versions'][filename]=p.read_text().strip()
 print(json.dumps(output,ensure_ascii=False,default=str))
