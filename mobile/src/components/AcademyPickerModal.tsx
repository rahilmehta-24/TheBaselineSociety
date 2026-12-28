import React, { useState, useEffect } from 'react';
import {
  View,
  Text,
  Modal,
  TextInput,
  TouchableOpacity,
  FlatList,
  StyleSheet,
  ActivityIndicator,
} from 'react-native';
import { apiClient } from '../api/client';

export interface AcademyMatch {
  id: number;
  name: string;
  city?: string;
  status: string;
  sports_offered?: string;
}

export interface AcademyPickerSelection {
  academy_choice: string; // academy id as string, 'new', or 'independent'
  label: string;
  other_academy_name?: string;
  other_academy_city?: string;
}

interface Props {
  visible: boolean;
  onClose: () => void;
  onSelect: (selection: AcademyPickerSelection) => void;
}

export default function AcademyPickerModal({ visible, onClose, onSelect }: Props) {
  const [query, setQuery] = useState('');
  const [city, setCity] = useState('');
  const [loading, setLoading] = useState(false);
  const [matches, setMatches] = useState<AcademyMatch[]>([]);
  const [addingNew, setAddingNew] = useState(false);
  const [newName, setNewName] = useState('');
  const [newCity, setNewCity] = useState('');
  const [error, setError] = useState<string | null>(null);

  const searchAcademies = async (qVal: string, cVal: string) => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiClient.get('/academies/search', {
        params: { q: qVal.trim(), city: cVal.trim() },
      });
      setMatches(Array.isArray(res.data) ? res.data : []);
    } catch {
      setError('Unable to load academies.');
      setMatches([]);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    if (visible) {
      searchAcademies(query, city);
    }
  }, [visible]);

  const handleConfirmNew = () => {
    if (newName.trim().length < 2) {
      setError('Please enter at least 2 characters for the academy name.');
      return;
    }
    onSelect({
      academy_choice: 'new',
      label: newName.trim(),
      other_academy_name: newName.trim(),
      other_academy_city: newCity.trim(),
    });
    onClose();
  };

  return (
    <Modal visible={visible} animationType="slide" transparent onRequestClose={onClose}>
      <View style={styles.backdrop}>
        <View style={styles.sheet}>
          <View style={styles.headerRow}>
            <Text style={styles.title}>Your academy</Text>
            <TouchableOpacity onPress={onClose} style={styles.closeBtn}>
              <Text style={styles.closeText}>Close</Text>
            </TouchableOpacity>
          </View>

          <Text style={styles.note}>
            If you are not on the roster, the academy gets an approval request; registration is not delayed.
          </Text>

          <View style={styles.searchRow}>
            <TextInput
              style={[styles.input, { flex: 1 }]}
              placeholder="Search by academy name"
              value={query}
              onChangeText={(t) => {
                setQuery(t);
                searchAcademies(t, city);
              }}
            />
            <TextInput
              style={[styles.input, { width: 120 }]}
              placeholder="City"
              value={city}
              onChangeText={(t) => {
                setCity(t);
                searchAcademies(query, t);
              }}
            />
          </View>

          {error && <Text style={styles.errorText}>{error}</Text>}

          {loading ? (
            <ActivityIndicator color="#0f5c46" style={{ marginVertical: 16 }} />
          ) : (
            <FlatList
              data={matches}
              keyExtractor={(item) => String(item.id)}
              style={{ maxHeight: 220 }}
              ListEmptyComponent={
                <Text style={styles.emptyText}>No matching academies found.</Text>
              }
              renderItem={({ item }) => (
                <TouchableOpacity
                  style={styles.matchRow}
                  onPress={() => {
                    onSelect({
                      academy_choice: String(item.id),
                      label: item.name,
                    });
                    onClose();
                  }}
                >
                  <Text style={styles.matchName}>{item.name}</Text>
                  <Text style={styles.matchMeta}>
                    {item.city || 'City TBA'} • {item.status}
                  </Text>
                </TouchableOpacity>
              )}
            />
          )}

          {addingNew ? (
            <View style={styles.newBox}>
              <TextInput
                style={styles.input}
                placeholder="New academy name *"
                value={newName}
                onChangeText={(t) => {
                  setNewName(t);
                  searchAcademies(t, newCity);
                }}
              />
              <TextInput
                style={[styles.input, { marginTop: 8 }]}
                placeholder="City"
                value={newCity}
                onChangeText={setNewCity}
              />
              <View style={styles.actionRow}>
                <TouchableOpacity style={styles.outlineBtn} onPress={() => setAddingNew(false)}>
                  <Text style={styles.outlineBtnText}>Back</Text>
                </TouchableOpacity>
                <TouchableOpacity style={styles.primaryBtn} onPress={handleConfirmNew}>
                  <Text style={styles.primaryBtnText}>Continue</Text>
                </TouchableOpacity>
              </View>
            </View>
          ) : (
            <View style={styles.actionRow}>
              <TouchableOpacity style={styles.outlineBtn} onPress={() => setAddingNew(true)}>
                <Text style={styles.outlineBtnText}>Add a new academy</Text>
              </TouchableOpacity>
              <TouchableOpacity
                style={styles.outlineBtn}
                onPress={() => {
                  onSelect({ academy_choice: 'independent', label: 'Independent' });
                  onClose();
                }}
              >
                <Text style={styles.outlineBtnText}>Independent</Text>
              </TouchableOpacity>
            </View>
          )}
        </View>
      </View>
    </Modal>
  );
}

const styles = StyleSheet.create({
  backdrop: {
    flex: 1,
    backgroundColor: 'rgba(20, 33, 28, 0.55)',
    justifyContent: 'flex-end',
  },
  sheet: {
    backgroundColor: '#ffffff',
    borderTopLeftRadius: 16,
    borderTopRightRadius: 16,
    padding: 20,
    maxHeight: '88%',
  },
  headerRow: {
    flexDirection: 'row',
    justifyContent: 'space-between',
    alignItems: 'center',
    marginBottom: 8,
  },
  title: { fontSize: 18, fontWeight: '700', color: '#14211c' },
  closeBtn: { padding: 8 },
  closeText: { color: '#0f5c46', fontWeight: '600' },
  note: { fontSize: 12, color: '#4c5b55', marginBottom: 12 },
  searchRow: { flexDirection: 'row', gap: 8, marginBottom: 10 },
  input: {
    minHeight: 44,
    borderWidth: 1,
    borderColor: '#d5ddd9',
    borderRadius: 8,
    paddingHorizontal: 12,
    backgroundColor: '#ffffff',
    color: '#14211c',
  },
  matchRow: {
    paddingVertical: 12,
    borderBottomWidth: 1,
    borderBottomColor: '#f3f6f4',
  },
  matchName: { fontSize: 14, fontWeight: '600', color: '#14211c' },
  matchMeta: { fontSize: 12, color: '#4c5b55', marginTop: 2 },
  emptyText: { textAlign: 'center', color: '#4c5b55', paddingVertical: 14 },
  errorText: { color: '#991b1b', fontSize: 12, marginBottom: 8 },
  newBox: { marginTop: 12 },
  actionRow: { flexDirection: 'row', gap: 10, marginTop: 14 },
  primaryBtn: {
    flex: 1,
    minHeight: 44,
    borderRadius: 8,
    backgroundColor: '#0f5c46',
    alignItems: 'center',
    justifyContent: 'center',
  },
  primaryBtnText: { color: '#ffffff', fontWeight: '600' },
  outlineBtn: {
    flex: 1,
    minHeight: 44,
    borderRadius: 8,
    borderWidth: 1,
    borderColor: '#d5ddd9',
    backgroundColor: '#ffffff',
    alignItems: 'center',
    justifyContent: 'center',
  },
  outlineBtnText: { color: '#14211c', fontWeight: '600' },
});
