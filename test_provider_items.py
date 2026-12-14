import copy
import unittest
from sidebar_data import sync_provider_items, validate_config


def token(key,name,**options):
    return dict(id=key,type='opencodex_today',provider=name,label=key,**options)


class ProviderItemTests(unittest.TestCase):
    def test_empty_discovery_and_replacement_keep_the_user_slot(self):
        empty={'version':1,'items':[]}
        self.assertEqual(sync_provider_items(empty,{'configuredProviders':[],'providers':{}}),empty)
        quota=dict(id='week',type='weekly_quota',label='周额度')
        config={'version':1,'items':[quota,token('old','A'),dict(id='tasks',type='tasks_done',label='任务')]}
        result=sync_provider_items(config,{'configuredProviders':['B'],'providers':{}})
        self.assertEqual([i['id'] for i in result['items']],['week','provider_b','tasks'])

    def test_same_provider_keeps_each_user_row_and_interleaved_modules(self):
        config=validate_config({'version':1,'quotaAccount':'secondary','items':[
            token('custom','A',enabled=False,gapAfter=-4,autoProvider=True),
            dict(id='quota',type='weekly_quota',label='剩余',gapAfter=6,enabled=False),
            dict(id='tasks',type='tasks_done',label='完成'),
            token('other','A',enabled=True,gapAfter=8),
            dict(id='end',type='services',label='服务')]})
        before=copy.deepcopy(config)
        report={'configuredProviders':['A','B','B'],'providers':{}}
        result=sync_provider_items(config,report)
        self.assertEqual(config,before)
        self.assertEqual(result['quotaAccount'],'secondary')
        self.assertEqual(result['items'][4]['provider'],'B')
        self.assertEqual(result['items'][:4]+result['items'][5:],before['items'])
        self.assertEqual(sync_provider_items(result,report),result)

    def test_unique_ids_across_all_modules_and_stable_after_reordering(self):
        config={'version':1,'items':[dict(id='provider_a_b',type='weekly_quota',label='周额度'),
                                    token('provider_a_b_2','old')]}
        names=['a/b','A B','a_b','A_B','中文','其他']
        result=sync_provider_items(config,{'providers':dict.fromkeys(names)})
        self.assertEqual([i['id'] for i in result['items'][:2]],['provider_a_b','provider_a_b_2'])
        self.assertEqual([i['provider'] for i in result['items'][2:]],names)
        self.assertEqual(len({i['id'] for i in result['items']}),len(names)+2)
        self.assertEqual(sync_provider_items(result,{'providers':dict.fromkeys(reversed(names))}),result)

    def test_empty_or_invalid_list_cannot_remove_idle_providers(self):
        config={'version':1,'items':[token('idle','A')]}
        for names in ([],[None,'','  ',{}],None,'invalid'):
            with self.subTest(names=names):
                result=sync_provider_items(config,{'configuredProviders':names,'providers':{'B':{},' ': {}}})
                self.assertEqual([i['provider'] for i in result['items']],['A','B'])

    def test_padded_legacy_name_preserves_settings_when_matched(self):
        config={'version':1,'items':[token('custom',' A ',enabled=False,gapAfter=-3)]}
        for names in ([],[' A ','A']):
            result=sync_provider_items(config,{'configuredProviders':names,'providers':{'A':{}}})
            self.assertEqual(result['items'],[token('custom','A',enabled=False,gapAfter=-3)])
        self.assertEqual(config['items'][0]['provider'],' A ')

    def test_authoritative_list_replaces_removed_providers_and_limits_only_new_items(self):
        config={'version':1,'items':[token('removed','old'),
            dict(id='quota',type='weekly_quota',label='周额度'),token('hidden','idle',enabled=False)]}
        names=[f'P{i}' for i in range(30)]
        report={'configuredProviders':['',' P0 ','P0',*names,'idle'],'providers':{'old':{}}}
        result=sync_provider_items(config,report)
        self.assertEqual([i['id'] for i in result['items'][:2]],['quota','hidden'])
        self.assertFalse(result['items'][1]['enabled'])
        self.assertEqual([i['provider'] for i in result['items'][2:]],names[:14])
        self.assertEqual(sync_provider_items(result,report),result)
        self.assertEqual(sync_provider_items(result,{'providers':{'overflow':{}}}),result)

    def test_usage_only_fallback_preserves_existing_and_appends_new(self):
        config={'version':1,'items':[{'id':'provider_ocx','type':'opencodex_today','provider':'OCX','label':'OCX','enabled':True},{'id':'weekly_quota','type':'weekly_quota','label':'周额度','enabled':True}],'services':[],'shortcuts':[]}
        result=sync_provider_items(config,{'providers':{'Anthropic':{'totalTokens':1},'openai':{'totalTokens':2}}})
        self.assertEqual([item['provider'] for item in result['items'] if item['type']=='opencodex_today'],['OCX','Anthropic','openai'])
    def test_configured_idle_provider_is_kept_and_ordered(self):
        config={'version':1,'items':[
            {'id':'ocx','type':'opencodex_today','provider':'OCX','label':'OCX','enabled':True},
            {'id':'skg','type':'opencodex_today','provider':'SKG','label':'SKG','enabled':True},
            {'id':'gpt','type':'opencodex_today','provider':'openai','label':'ChatGPT','enabled':True},
            {'id':'weekly_quota','type':'weekly_quota','label':'周额度','enabled':True}],
            'services':[],'shortcuts':[]}
        report={'configuredProviders':['openai','SKG','OCX'],'providers':{'SKG':{},'openai':{}}}
        result=sync_provider_items(config,report)
        providers=[item['provider'] for item in result['items'] if item['type']=='opencodex_today']
        self.assertEqual(providers,['OCX','SKG','openai'])
    def test_existing_management_order_wins_over_usage_order(self):
        config={'version':1,'items':[
            {'id':'ocx','type':'opencodex_today','provider':'OCX','label':'OCX','enabled':True},
            {'id':'skg','type':'opencodex_today','provider':'SKG','label':'SKG','enabled':True},
            {'id':'gpt','type':'opencodex_today','provider':'openai','label':'ChatGPT','enabled':True},
            {'id':'weekly_quota','type':'weekly_quota','label':'周额度','enabled':True}],
            'services':[],'shortcuts':[]}
        result=sync_provider_items(config,{'providers':{'SKG':{},'openai':{},'OCX':{}}})
        providers=[item['provider'] for item in result['items'] if item['type']=='opencodex_today']
        self.assertEqual(providers,['OCX','SKG','openai'])
    def test_new_provider_appends_after_existing_providers(self):
        config={'version':1,'items':[
            {'id':'ocx','type':'opencodex_today','provider':'OCX','label':'OCX','enabled':True},
            {'id':'weekly_quota','type':'weekly_quota','label':'周额度','enabled':True}],
            'services':[],'shortcuts':[]}
        result=sync_provider_items(config,{'providers':{'Anthropic':{},'OCX':{}}})
        providers=[item['provider'] for item in result['items'] if item['type']=='opencodex_today']
        self.assertEqual(providers,['OCX','Anthropic'])
    def test_sync_returns_distinct_config_and_does_not_mutate_input(self):
        config={'version':1,'items':[
            {'id':'gpt','type':'opencodex_today','provider':'openai','label':'ChatGPT','enabled':True},
            {'id':'weekly_quota','type':'weekly_quota','label':'周额度','enabled':True}],
            'services':[],'shortcuts':[]}
        result=sync_provider_items(config,{'providers':{'openai':{}}})
        self.assertIsNot(result,config)
        self.assertEqual(config['items'][0]['label'],'ChatGPT')
        self.assertEqual(result['items'][0]['label'],'ChatGPT')
if __name__=='__main__':unittest.main()
