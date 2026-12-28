import React, { useState, useEffect } from 'react';
import {
  View,
  Text,
  StyleSheet,
  ScrollView,
  RefreshControl,
  ActivityIndicator,
  TouchableOpacity,
} from 'react-native';
import { useSafeAreaInsets } from 'react-native-safe-area-context';
import { Award, Bell, Calendar, Clock } from 'lucide-react-native';
import { useAuthStore } from '../state/authStore';
import { apiClient } from '../api/client';
import AcademyPickerModal, { AcademyPickerSelection } from '../components/AcademyPickerModal';

export interface LeaderboardPlayer {
  rank: number;
  id: number;
  name: string;
  points: number;
  academy?: string;
  age_category?: string;
  win_rate?: number;
}

export interface AnnouncementItem {
  id: number;
  title: string;
  desc?: string;
  content?: string;
  date?: string;
  created_at?: string;
  academy_name?: string;
}

export interface BatchItem {
  id: number;
  name: string;
  days_of_week?: string;
  start_time: string;
  end_time: string;
}

export interface EventItem {
  id: number;
  name: string;
  status: string;
  start_date?: string;
}

type HubTab = 'overview' | 'batches' | 'events' | 'notices';

export default function AcademyScreen() {
  const insets = useSafeAreaInsets();
  const { player, user } = useAuthStore();
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [activeTab, setActiveTab] = useState<HubTab>('overview');
  const [pickerVisible, setPickerVisible] = useState(false);
  const [selectedAcademy, setSelectedAcademy] = useState<AcademyPickerSelection | null>(null);
  const [announcements, setAnnouncements] = useState<AnnouncementItem[]>([]);
  const [batches, setBatches] = useState<BatchItem[]>([]);
  const [events, setEvents] = useState<EventItem[]>([]);
  const [rankings, setRankings] = useState<LeaderboardPlayer[]>([]);
  const [activeMembersCount, setActiveMembersCount] = useState<number>(0);

  const fetchData = async (academyId?: number) => {
    try {
      const requests: Promise<any>[] = [
        apiClient.get('/leaderboard'),
        apiClient.get('/announcements'),
      ];
      if (academyId) {
        requests.push(apiClient.get(`/academies/${academyId}/hub`));
      }

      const results = await Promise.allSettled(requests);

      if (results[0].status === 'fulfilled' && results[0].value.data?.success) {
        setRankings(results[0].value.data.rankings || []);
      } else {
        setRankings([]);
      }

      if (results[1].status === 'fulfilled' && results[1].value.data?.success) {
        setAnnouncements(results[1].value.data.announcements || []);
      }

      if (academyId && results[2] && results[2].status === 'fulfilled') {
        const hub = results[2].value.data;
        setBatches(hub.batches || []);
        setEvents(hub.events || []);
        if (Array.isArray(hub.notices) && hub.notices.length > 0) {
          setAnnouncements(hub.notices);
        }
        setActiveMembersCount(hub.active_member_count || 0);
      }
    } catch {
      setRankings([]);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    const id = selectedAcademy && /^\d+$/.test(selectedAcademy.academy_choice)
      ? Number(selectedAcademy.academy_choice)
      : undefined;
    fetchData(id);
  }, [selectedAcademy]);

  const onRefresh = async () => {
    setRefreshing(true);
    const id = selectedAcademy && /^\d+$/.test(selectedAcademy.academy_choice)
      ? Number(selectedAcademy.academy_choice)
      : undefined;
    await fetchData(id);
    setRefreshing(false);
  };

  const academyTitle = selectedAcademy
    ? selectedAcademy.label
    : player?.academy || 'The Baseline Society';

  return (
    <View style={[styles.container, { paddingTop: Math.max(insets.top, 16) }]}>
      <View style={styles.header}>
        <View style={{ flex: 1 }}>
          <Text style={styles.title}>Academies</Text>
          <Text style={styles.subtitle}>{academyTitle}</Text>
        </View>
        <TouchableOpacity style={styles.pickerBtn} onPress={() => setPickerVisible(true)}>
          <Text style={styles.pickerBtnText}>Your academy</Text>
        </TouchableOpacity>
      </View>

      {/* Hub Tabs: Overview, Batches, Events, Notices */}
      <View style={styles.tabsRow}>
        {(['overview', 'batches', 'events', 'notices'] as HubTab[]).map((tab) => (
          <TouchableOpacity
            key={tab}
            style={[styles.tabBtn, activeTab === tab && styles.tabBtnActive]}
            onPress={() => setActiveTab(tab)}
          >
            <Text style={[styles.tabText, activeTab === tab && styles.tabTextActive]}>
              {tab.charAt(0).toUpperCase() + tab.slice(1)}
            </Text>
          </TouchableOpacity>
        ))}
      </View>

      <ScrollView
        showsVerticalScrollIndicator={false}
        contentContainerStyle={styles.content}
        refreshControl={
          <RefreshControl refreshing={refreshing} onRefresh={onRefresh} tintColor="#0f5c46" />
        }
      >
        {loading ? (
          <View style={styles.centerBox}>
            <ActivityIndicator color="#0f5c46" size="small" />
          </View>
        ) : (
          <>
            {activeTab === 'overview' && (
              <View style={styles.card}>
                <Text style={styles.cardTitle}>{academyTitle}</Text>
                <Text style={styles.cardMeta}>
                  Status: {user ? 'Signed in' : 'Guest'} • Active Squad: {activeMembersCount} • Batches: {batches.length}
                </Text>
              </View>
            )}

            {activeTab === 'batches' && (
              batches.length === 0 ? (
                <View style={styles.card}>
                  <Clock size={22} color="#4c5b55" />
                  <Text style={styles.emptyTitle}>No Batches Loaded</Text>
                  <Text style={styles.cardMeta}>Select a verified academy to view 6 AM – 9 PM training batches.</Text>
                </View>
              ) : (
                batches.map((b) => (
                  <View key={b.id} style={styles.card}>
                    <Text style={styles.cardTitle}>{b.name}</Text>
                    <Text style={styles.cardMeta}>
                      {b.start_time} – {b.end_time} {b.days_of_week ? `• ${b.days_of_week}` : ''}
                    </Text>
                  </View>
                ))
              )
            )}

            {activeTab === 'events' && (
              events.length === 0 ? (
                <View style={styles.card}>
                  <Calendar size={22} color="#4c5b55" />
                  <Text style={styles.emptyTitle}>No Public Events</Text>
                  <Text style={styles.cardMeta}>Select an academy to view hosted events.</Text>
                </View>
              ) : (
                events.map((e) => (
                  <View key={e.id} style={styles.card}>
                    <Text style={styles.cardTitle}>{e.name}</Text>
                    <Text style={styles.cardMeta}>{e.start_date || 'Date TBA'} • {e.status}</Text>
                  </View>
                ))
              )
            )}

            {activeTab === 'notices' && (
              announcements.length === 0 ? (
                <View style={styles.card}>
                  <Bell size={22} color="#4c5b55" />
                  <Text style={styles.emptyTitle}>No Active Notices</Text>
                  <Text style={styles.cardMeta}>No bulletin notices posted at this time.</Text>
                </View>
              ) : (
                announcements.map((item) => (
                  <View key={item.id} style={styles.card}>
                    <Text style={styles.cardTitle}>{item.title}</Text>
                    <Text style={styles.cardMeta}>{item.desc || item.content}</Text>
                  </View>
                ))
              )
            )}

            {/* Circuit Ladder Rankings (preserved) */}
            <Text style={styles.sectionTitle}>CIRCUIT LADDER RANKINGS</Text>
            {rankings.length === 0 ? (
              <View style={styles.card}>
                <Award size={22} color="#4c5b55" />
                <Text style={styles.emptyTitle}>No Ranking Points Yet</Text>
                <Text style={styles.cardMeta}>Rankings populate as tournament matches conclude.</Text>
              </View>
            ) : (
              <View style={styles.card}>
                {rankings.map((r, i) => (
                  <View key={r.id || r.rank} style={[styles.rankRow, i > 0 && styles.rankRowBorder]}>
                    <View style={styles.rankBadge}>
                      <Text style={styles.rankNum}>{r.rank}</Text>
                    </View>
                    <View style={{ flex: 1 }}>
                      <Text style={styles.rankName}>{r.name}</Text>
                      <Text style={styles.cardMeta}>{r.academy || 'Independent'}</Text>
                    </View>
                    <Text style={styles.rankPoints}>{r.points} pts</Text>
                  </View>
                ))}
              </View>
            )}
          </>
        )}
      </ScrollView>

      <AcademyPickerModal
        visible={pickerVisible}
        onClose={() => setPickerVisible(false)}
        onSelect={(sel) => setSelectedAcademy(sel)}
      />
    </View>
  );
}

const styles = StyleSheet.create({
  container: { flex: 1, backgroundColor: '#f3f6f4' },
  header: {
    flexDirection: 'row',
    alignItems: 'center',
    paddingHorizontal: 16,
    paddingBottom: 12,
    gap: 10,
  },
  title: { fontSize: 22, fontWeight: '700', color: '#14211c' },
  subtitle: { fontSize: 13, color: '#4c5b55', marginTop: 2 },
  pickerBtn: {
    minHeight: 44,
    paddingHorizontal: 14,
    borderRadius: 8,
    backgroundColor: '#0f5c46',
    alignItems: 'center',
    justifyContent: 'center',
  },
  pickerBtnText: { color: '#ffffff', fontWeight: '600', fontSize: 13 },
  tabsRow: {
    flexDirection: 'row',
    paddingHorizontal: 16,
    gap: 8,
    marginBottom: 12,
  },
  tabBtn: {
    minHeight: 38,
    paddingHorizontal: 12,
    borderRadius: 8,
    borderWidth: 1,
    borderColor: '#d5ddd9',
    backgroundColor: '#ffffff',
    alignItems: 'center',
    justifyContent: 'center',
  },
  tabBtnActive: { backgroundColor: '#0f5c46', borderColor: '#0f5c46' },
  tabText: { fontSize: 13, fontWeight: '600', color: '#4c5b55' },
  tabTextActive: { color: '#ffffff' },
  content: { padding: 16, gap: 12 },
  centerBox: { paddingVertical: 24, alignItems: 'center' },
  card: {
    backgroundColor: '#ffffff',
    borderWidth: 1,
    borderColor: '#d5ddd9',
    borderRadius: 12,
    padding: 16,
    gap: 6,
  },
  cardTitle: { fontSize: 15, fontWeight: '700', color: '#14211c' },
  cardMeta: { fontSize: 13, color: '#4c5b55' },
  emptyTitle: { fontSize: 14, fontWeight: '700', color: '#14211c', marginTop: 4 },
  sectionTitle: {
    fontSize: 12,
    fontWeight: '700',
    color: '#4c5b55',
    marginTop: 8,
    letterSpacing: 0.5,
  },
  rankRow: { flexDirection: 'row', alignItems: 'center', paddingVertical: 10, gap: 10 },
  rankRowBorder: { borderTopWidth: 1, borderTopColor: '#f3f6f4' },
  rankBadge: {
    width: 28,
    height: 28,
    borderRadius: 14,
    backgroundColor: '#f3f6f4',
    alignItems: 'center',
    justifyContent: 'center',
  },
  rankNum: { fontSize: 12, fontWeight: '700', color: '#14211c' },
  rankName: { fontSize: 14, fontWeight: '600', color: '#14211c' },
  rankPoints: { fontSize: 14, fontWeight: '700', color: '#0f5c46' },
});
